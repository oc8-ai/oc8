"""Shared fixtures for the email capa: a real GreenMail server in a container,
a STARTTLS front for it, and the capa's own modules.

GreenMail (pinned below) speaks IMAP, POP3 and SMTP in plain text and over
implicit TLS, but offers no STARTTLS on any protocol. The STARTTLS tests
therefore go through `_StartTlsFront`: a small local server that answers the
plain-text opening of each protocol itself, offers STARTTLS (STLS on POP3),
completes the TLS handshake with a certificate from a test CA, and from there
relays the encrypted session to GreenMail's plain port. The client code under
test never knows the difference.

Certificates are verified in the tests too. Only `trust_test_certificates`
swaps the capa's `tls_context` for one that trusts the test CA (for the front,
host name checked) and GreenMail's own self-signed certificate (for its
implicit-TLS ports, which are reached by IP and whose certificate names no host).
Production code always uses the system trust store.
"""

from __future__ import annotations

import base64
import datetime as dt
import email
import email.policy
import imaplib
import ipaddress
import json
import os
import select
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import unquote

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

# Same workaround as backend/tests/conftest.py: Docker Desktop for Mac cannot
# mount the docker socket for testcontainers' Ryuk reaper; the `with` block
# below still removes the container.
if sys.platform == "darwin":
    os.environ.setdefault("TESTCONTAINERS_RYUK_DISABLED", "true")

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

GREENMAIL_IMAGE = "greenmail/standalone:2.1.3"
HOST = "127.0.0.1"
#: The STARTTLS front's certificate names this host, and the test trust only
#: checks the host name for it.
FRONT_HOST = "localhost"

AGENT = {"login": "agent", "password": "Sup3r-secret_pw", "address": "agent@example.com"}
ALICE = {"login": "alice", "password": "alice-pw-123", "address": "alice@example.com"}
BOB = {"login": "bob", "password": "bob-pw-123", "address": "bob@example.com"}

_PORTS = {
    "smtp": 3025,
    "smtps": 3465,
    "pop3": 3110,
    "pop3s": 3995,
    "imap": 3143,
    "imaps": 3993,
    "api": 8080,
}


def _evict() -> None:
    """Drop this capa's generic top-level packages from `sys.modules`, so a
    sibling capa's `mcp_bridge` never answers our import and ours is never
    left behind for theirs (same reasoning as microsoft365's tests)."""
    for name in [
        n
        for n in sys.modules
        if n in {"mcp_bridge", "events", "credential"}
        or n.startswith(("mcp_bridge.", "events.", "credential."))
    ]:
        del sys.modules[name]


def _import_capa() -> dict[str, ModuleType]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        import credential
        import events.source as source
        from mcp_bridge import __main__ as bridge
        from mcp_bridge import jmap, jmap_mail, mailbox, tools, webclient
    finally:
        sys.path.remove(str(PLUGIN_ROOT))
        _evict()
    return {
        "mailbox": mailbox,
        "tools": tools,
        "webclient": webclient,
        "jmap": jmap,
        "jmap_mail": jmap_mail,
        "bridge": bridge,
        "source": source,
        "credential": credential,
        # The copy the core-process modules load by file path.
        "core_mailbox": source.mailbox,
        "core_jmap": credential.load_bridge_module("jmap"),
    }


_CAPA = _import_capa()


@pytest.fixture
def mailbox() -> ModuleType:
    return _CAPA["mailbox"]


@pytest.fixture
def webclient() -> ModuleType:
    return _CAPA["webclient"]


@pytest.fixture
def jmap() -> ModuleType:
    return _CAPA["jmap"]


@pytest.fixture
def jmap_mail() -> ModuleType:
    return _CAPA["jmap_mail"]


@pytest.fixture
def core_jmap() -> ModuleType:
    return _CAPA["core_jmap"]


@pytest.fixture
def tools() -> ModuleType:
    return _CAPA["tools"]


@pytest.fixture
def bridge() -> ModuleType:
    return _CAPA["bridge"]


@pytest.fixture
def source() -> ModuleType:
    return _CAPA["source"]


@pytest.fixture
def credential() -> ModuleType:
    return _CAPA["credential"]


@pytest.fixture
def core_mailbox() -> ModuleType:
    return _CAPA["core_mailbox"]


# --- certificates -----------------------------------------------------------


@dataclass(frozen=True)
class TestPki:
    ca_pem: str
    server_context: ssl.SSLContext


def _make_pki(names: Sequence[str] = ()) -> TestPki:
    """A test CA and a server certificate from it for `FRONT_HOST`, `HOST`
    and the extra DNS `names`."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "oc8 email capa test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, FRONT_HOST)]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(FRONT_HOST),
                    *(x509.DNSName(name) for name in names),
                    x509.IPAddress(ipaddress.ip_address(HOST)),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    folder = Path(tempfile.mkdtemp(prefix="oc8-email-pki-"))
    cert_file = folder / "leaf.pem"
    key_file = folder / "leaf.key"
    cert_file.write_bytes(leaf_cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_context.load_cert_chain(str(cert_file), str(key_file))
    return TestPki(
        ca_pem=ca_cert.public_bytes(serialization.Encoding.PEM).decode(),
        server_context=server_context,
    )


# --- the STARTTLS front -----------------------------------------------------


class _StartTlsFront:
    """Answers the plain-text opening of one protocol, upgrades to TLS on
    STARTTLS/STLS, then relays to GreenMail's plain port (whose own greeting is
    swallowed, since the client already had one)."""

    def __init__(self, protocol: str, upstream: tuple[str, int], context: ssl.SSLContext):
        self.protocol = protocol
        self.upstream = upstream
        self.context = context
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((HOST, 0))
        self.sock.listen(16)
        self.port = int(self.sock.getsockname()[1])
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        client.settimeout(30)
        try:
            if self._opening(client):
                self._relay(client)
        except (OSError, ssl.SSLError):
            pass
        finally:
            client.close()

    @staticmethod
    def _line(sock: socket.socket) -> bytes:
        out = b""
        while not out.endswith(b"\n"):
            chunk = sock.recv(1)
            if not chunk:
                raise OSError("closed")
            out += chunk
        return out

    def _opening(self, client: socket.socket) -> bool:
        """The plain-text phase. True once the client asked for TLS."""
        send = client.sendall
        if self.protocol == "smtp":
            send(b"220 localhost ESMTP test front\r\n")
            while True:
                line = self._line(client).strip().upper()
                if line.startswith((b"EHLO", b"HELO")):
                    send(b"250-localhost\r\n250 STARTTLS\r\n")
                elif line == b"STARTTLS":
                    send(b"220 Ready to start TLS\r\n")
                    return True
                elif line == b"QUIT":
                    send(b"221 Bye\r\n")
                    return False
                else:
                    send(b"530 Must issue a STARTTLS command first\r\n")
        if self.protocol == "imap":
            send(b"* OK test front ready\r\n")
            while True:
                tag, _, command = self._line(client).strip().partition(b" ")
                command = command.upper()
                if command == b"CAPABILITY":
                    send(
                        b"* CAPABILITY IMAP4rev1 STARTTLS LOGINDISABLED\r\n" + tag + b" OK done\r\n"
                    )
                elif command == b"STARTTLS":
                    send(tag + b" OK Begin TLS negotiation now\r\n")
                    return True
                elif command == b"LOGOUT":
                    send(b"* BYE\r\n" + tag + b" OK bye\r\n")
                    return False
                else:
                    send(tag + b" BAD STARTTLS first\r\n")
        # pop3
        send(b"+OK test front ready\r\n")
        while True:
            command = self._line(client).strip().upper()
            if command == b"CAPA":
                send(b"+OK\r\nSTLS\r\nUIDL\r\n.\r\n")
            elif command == b"STLS":
                send(b"+OK Begin TLS negotiation\r\n")
                return True
            elif command == b"QUIT":
                send(b"+OK Bye\r\n")
                return False
            else:
                send(b"-ERR STLS first\r\n")

    def _relay(self, client: socket.socket) -> None:
        tls = self.context.wrap_socket(client, server_side=True)
        upstream = socket.create_connection(self.upstream, timeout=30)
        try:
            self._line(upstream)  # GreenMail's greeting; the client had ours
            while True:
                if not tls.pending():
                    ready, _, _ = select.select([tls, upstream], [], [], 30)
                    if not ready:
                        return
                else:
                    ready = [tls]
                if tls in ready:
                    data = tls.recv(65536)
                    if not data:
                        return
                    upstream.sendall(data)
                if upstream in ready:
                    data = upstream.recv(65536)
                    if not data:
                        return
                    tls.sendall(data)
        finally:
            upstream.close()
            tls.close()

    def close(self) -> None:
        self.sock.close()


# --- GreenMail --------------------------------------------------------------


@dataclass
class GreenMail:
    ports: dict[str, int]
    front_ports: dict[str, int]
    greenmail_pem: str
    ca_pem: str

    def api(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        request = urllib.request.Request(
            f"http://{HOST}:{self.ports['api']}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    def purge(self) -> None:
        self.api("POST", "/api/mail/purge")

    def imap(self, user: dict[str, str] = AGENT) -> imaplib.IMAP4:
        """A plain-text IMAP session for preparing and checking test data
        (test plumbing only; the capa itself never speaks plain text)."""
        conn = imaplib.IMAP4(HOST, self.ports["imap"], timeout=30)
        conn.login(user["login"], user["password"])
        return conn

    def append(
        self, raw: bytes, *, folder: str = "INBOX", user: dict[str, str] = AGENT, seen: bool = False
    ) -> None:
        conn = self.imap(user)
        try:
            typ, data = conn.append(
                folder, "(\\Seen)" if seen else None, imaplib.Time2Internaldate(time.time()), raw
            )
            assert typ == "OK", data
        finally:
            conn.logout()

    def messages(self, user: dict[str, str] = AGENT, folder: str = "INBOX") -> list[bytes]:
        conn = self.imap(user)
        try:
            conn.select(folder)
            typ, data = conn.uid("SEARCH", "ALL")
            assert typ == "OK"
            out: list[bytes] = []
            for uid in data[0].split():
                typ, fetched = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                assert typ == "OK"
                out.extend(item[1] for item in fetched if isinstance(item, tuple))
            return out
        finally:
            conn.logout()

    def fields(
        self,
        *,
        protocol: str = "imap",
        security: str = "ssl",
        smtp_security: str = "ssl",
        user: dict[str, str] = AGENT,
        **overrides: str,
    ) -> dict[str, str]:
        """A `mail_account` login for this server."""
        if security == "ssl":
            incoming = (HOST, self.ports[f"{protocol}s"])
        else:
            incoming = (FRONT_HOST, self.front_ports[protocol])
        if smtp_security == "ssl":
            outgoing = (HOST, self.ports["smtps"])
        else:
            outgoing = (FRONT_HOST, self.front_ports["smtp"])
        values = {
            "incoming_protocol": protocol,
            "incoming_host": incoming[0],
            "incoming_port": str(incoming[1]),
            "incoming_security": security,
            "smtp_host": outgoing[0],
            "smtp_port": str(outgoing[1]),
            "smtp_security": smtp_security,
            "username": user["login"],
            "password": user["password"],
            "from_address": user["address"],
            "from_name": "Agent Smith",
        }
        values.update(overrides)
        return values


def _wait_for_api(port: int) -> None:
    deadline = time.monotonic() + 60
    while True:
        try:
            with urllib.request.urlopen(
                f"http://{HOST}:{port}/api/service/readiness", timeout=5
            ) as response:
                if response.status == 200:
                    return
        except OSError:
            if time.monotonic() > deadline:
                raise
        time.sleep(0.5)


@pytest.fixture(scope="session")
def greenmail_server() -> Iterator[GreenMail]:
    users = ",".join(
        f"{u['login']}:{u['password']}@{u['address'].split('@')[1]}" for u in (AGENT, ALICE, BOB)
    )
    container = (
        DockerContainer(GREENMAIL_IMAGE)
        .with_env(
            "GREENMAIL_OPTS",
            # Not `greenmail.auth.disabled`, in any spelling: its mere presence
            # turns the password check off.
            f"-Dgreenmail.setup.test.all -Dgreenmail.hostname=0.0.0.0 -Dgreenmail.users={users}",
        )
        .with_exposed_ports(*_PORTS.values())
        .waiting_for(LogMessageWaitStrategy("Starting GreenMail API server"))
    )
    with container:
        ports = {name: int(container.get_exposed_port(port)) for name, port in _PORTS.items()}
        _wait_for_api(ports["api"])
        pki = _make_pki()
        fronts = {
            protocol: _StartTlsFront(protocol, (HOST, ports[protocol]), pki.server_context)
            for protocol in ("smtp", "imap", "pop3")
        }
        try:
            yield GreenMail(
                ports=ports,
                front_ports={protocol: front.port for protocol, front in fronts.items()},
                greenmail_pem=ssl.get_server_certificate((HOST, ports["imaps"])),
                ca_pem=pki.ca_pem,
            )
        finally:
            for front in fronts.values():
                front.close()


#: The bridge's own allowlist for mail servers on internal addresses.
BRIDGE_ALLOWLIST = "OC8_MCP_EMAIL_ALLOWED_PRIVATE"


@pytest.fixture
def greenmail(greenmail_server: GreenMail, monkeypatch: pytest.MonkeyPatch) -> GreenMail:
    """GreenMail, emptied. It listens on loopback, which the bridge refuses
    unless its allowlist names it (as an operator would for a mail server on
    the company network)."""
    monkeypatch.setenv(BRIDGE_ALLOWLIST, "127.0.0.1/32,::1/128")
    greenmail_server.purge()
    return greenmail_server


@pytest.fixture
def trust_test_certificates(
    greenmail_server: GreenMail, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str], ssl.SSLContext]:
    """The capa's TLS trust, for tests only: the test CA (host name checked)
    for the STARTTLS front, GreenMail's own self-signed certificate (chain
    checked, no host name in it to check) for its implicit-TLS ports."""

    def context(host: str, ca_certificate: str = "") -> ssl.SSLContext:
        if host == FRONT_HOST:
            return ssl.create_default_context(cadata=greenmail_server.ca_pem)
        ctx = ssl.create_default_context(cadata=greenmail_server.greenmail_pem)
        ctx.check_hostname = False
        return ctx

    for module in (_CAPA["mailbox"], _CAPA["core_mailbox"]):
        monkeypatch.setattr(module, "tls_context", context)
    return context


@pytest.fixture
def allow_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core refuses mail servers on internal addresses unless the operator
    allows them; the test server is on loopback."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "outbound_allowed_private", "127.0.0.1/32,::1/128")


@pytest.fixture
def mail_env(
    greenmail: GreenMail,
    trust_test_certificates: Callable[[str], ssl.SSLContext],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., dict[str, str]]:
    """Point the bridge's environment at a GreenMail login, the way core hands
    the login to the bridge (`credential_env_fields`)."""
    mailbox = _CAPA["mailbox"]

    def apply(**kwargs: Any) -> dict[str, str]:
        fields = greenmail.fields(**kwargs)
        for env_name, field_key in mailbox.ENV_FIELDS.items():
            if field_key in fields:
                monkeypatch.setenv(env_name, fields[field_key])
            else:
                monkeypatch.delenv(env_name, raising=False)
        return fields

    apply()
    return apply


def raw_mail(
    *,
    subject: str = "Hello",
    sender: str = "Alice <alice@example.com>",
    to: str = "agent@example.com",
    body: str = "Hi agent,\nplease have a look.\n",
    message_id: str | None = "<m1@example.com>",
    headers: dict[str, str | list[str]] | None = None,
    attachments: list[tuple[str, str, bytes]] | None = None,
    html: str | None = None,
) -> bytes:
    """A test mail as raw bytes."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = "Fri, 20 Nov 2026 10:00:00 +0000"
    if message_id:
        msg["Message-ID"] = message_id
    for name, value in (headers or {}).items():
        for one in [value] if isinstance(value, str) else value:
            msg[name] = one
    if html is not None:
        msg.set_content(html, subtype="html")
    else:
        msg.set_content(body)
    for name, mime, data in attachments or []:
        maintype, _, subtype = mime.partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


@pytest.fixture
def make_mail() -> Callable[..., bytes]:
    return raw_mail


# --- a fake HTTPS server (JMAP, CalDAV, CardDAV) ----------------------------

#: Extra names the fake HTTPS server's certificate carries. Tests map them to
#: loopback with their own guard.
WEB_NAMES = (
    "dav.example.test",
    "p52-dav.example.test",
    "evil.test",
    "example.test",
    "api.example.test",
)


@dataclass
class WebRequest:
    method: str
    path: str
    headers: dict[str, str]  # lower-cased names
    body: bytes


#: A route answers one request: it gets the handler (`handler.reply(...)`,
#: or anything at all written to `handler.wfile`) and the request.
Route = Callable[[Any, WebRequest], None]


def send(
    handler: Any,
    status: int = 200,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    *,
    length: bool = True,
) -> None:
    """Write a whole HTTP/1.1 answer, then close."""
    head = f"HTTP/1.1 {status} {'OK' if status < 300 else 'Status'}\r\n"
    out = dict(headers or {})
    if length:
        out.setdefault("Content-Length", str(len(body)))
    out["Connection"] = "close"
    head += "".join(f"{k}: {v}\r\n" for k, v in out.items())
    handler.wfile.write(head.encode("latin-1") + b"\r\n" + body)
    handler.close_connection = True


class FakeHttps:
    """A threaded HTTPS server on loopback with a certificate from its own
    test CA (`ca_pem`) for `localhost`, 127.0.0.1 and `WEB_NAMES`. Paths are
    answered by `routes`; every request is recorded in `requests`."""

    def __init__(self, pki: TestPki) -> None:
        import http.server

        self.ca_pem = pki.ca_pem
        self.routes: dict[str, Route] = {}
        self.requests: list[WebRequest] = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                self.request.settimeout(10)
                self.request = pki.server_context.wrap_socket(self.request, server_side=True)
                super().setup()

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def reply(
                self,
                status: int = 200,
                body: bytes = b"",
                headers: dict[str, str] | None = None,
            ) -> None:
                send(self, status, body, headers)

            def _any(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                request = WebRequest(
                    self.command,
                    self.path,
                    {k.lower(): v for k, v in self.headers.items()},
                    self.rfile.read(size) if size else b"",
                )
                fake.requests.append(request)
                route = fake.routes.get(self.path.split("?", 1)[0])
                if route is None:
                    send(self, 404, b"not found")
                else:
                    route(self, request)

            do_GET = do_POST = do_PUT = do_PROPFIND = do_REPORT = do_HEAD = _any

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request: Any, client_address: Any) -> None:
                pass  # failed handshakes are part of the tests

        self.server = Server((HOST, 0), Handler)
        self.port = int(self.server.server_address[1])
        threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        ).start()

    def url(self, path: str = "/", host: str = FRONT_HOST) -> str:
        return f"https://{host}:{self.port}{path}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture(scope="session")
def web_pki() -> TestPki:
    return _make_pki(WEB_NAMES)


@pytest.fixture
def https_server(web_pki: TestPki) -> Iterator[FakeHttps]:
    server = FakeHttps(web_pki)
    try:
        yield server
    finally:
        server.close()


# --- a fake JMAP server -----------------------------------------------------

PASSWORD = "Sup3r-secret_pw"
BASIC = "Basic " + base64.b64encode(f"agent:{PASSWORD}".encode()).decode()
CORE = "urn:ietf:params:jmap:core"
MAIL = "urn:ietf:params:jmap:mail"
SUBMISSION = "urn:ietf:params:jmap:submission"


class JmapMethodError(Exception):
    """Raised by a `FakeJmap` method to answer with a method error; its
    argument is the error type."""


class FakeJmap:
    """A JMAP mail server on the fake HTTPS server: a session, an API that
    answers Mailbox/get, Email/query, Email/get, Email/changes and
    SearchSnippet/get from
    `mailboxes` and `emails` (resolving back-references), downloads from
    `blobs`, uploads into `blobs` (kept in `uploads` too), and the writing
    methods: Identity/get, Email/import, Email/set and EmailSubmission/set
    (with its implicit Email/set). Every method call is kept in `calls`;
    `refuse` maps a method to the SetError type its one object gets.

    Every mail the server takes in (`add`, `add_raw`, `Email/import`) is
    logged in `log`, and so is every update and destroy; the Email state is
    `e<how many>`, and `Email/changes` lists the mails created, updated and
    destroyed since a state (at most `max_changes` at once,
    when set), or answers `cannotCalculateChanges` for a state it does not
    know or while `cannot_calculate` is set."""

    def __init__(self, server: FakeHttps) -> None:
        self.server = server
        self.base = f"https://localhost:{server.port}"
        self.mailboxes: list[dict[str, Any]] = [
            {"id": "M1", "name": "Inbox", "parentId": None, "role": "inbox"},
            {"id": "M2", "name": "Sent", "parentId": None, "role": "sent"},
            {"id": "M3", "name": "Projects", "parentId": None, "role": None},
            {"id": "M4", "name": "Alpha", "parentId": "M3", "role": None},
            {"id": "M5", "name": "Trash", "parentId": None, "role": "trash"},
        ]
        self.emails: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.snippets: dict[str, str] = {}
        self.downloads: list[str] = []
        self.uploads: list[bytes] = []
        self.identities: list[dict[str, Any]] = [
            {"id": "I0", "email": "someone-else@example.test", "name": "", "bcc": None},
            {"id": "I1", "email": "agent@example.test", "name": "Agent", "bcc": None},
        ]
        self.submissions: list[dict[str, Any]] = []
        self.refuse: dict[str, str] = {}
        self.log: list[tuple[str, str]] = []
        self.cannot_calculate = False
        self.max_changes: int | None = None
        #: blobId -> the HTTP status its download answers with instead.
        self.fail_downloads: dict[str, int] = {}
        #: method -> the method error it answers with instead.
        self.method_errors: dict[str, str] = {}
        session = {
            "capabilities": {
                CORE: {"maxCallsInRequest": 16, "maxObjectsInGet": 500},
                MAIL: {},
                SUBMISSION: {},
            },
            "accounts": {
                "A1": {
                    "name": "agent@example.test",
                    "accountCapabilities": {MAIL: {}, SUBMISSION: {}},
                }
            },
            "primaryAccounts": {MAIL: "A1", SUBMISSION: "A1"},
            "username": "agent",
            "apiUrl": f"{self.base}/jmap/api",
            "downloadUrl": (
                f"{self.base}/jmap/download/{{accountId}}/{{blobId}}/{{name}}?type={{type}}"
            ),
            "uploadUrl": f"{self.base}/jmap/upload/{{accountId}}/",
            "state": "s1",
        }

        def session_route(handler: Any, request: WebRequest) -> None:
            if request.headers.get("authorization") != BASIC:
                handler.reply(401, b"")
            else:
                handler.reply(200, json.dumps(session).encode())

        server.routes["/jmap/session"] = session_route
        server.routes["/jmap/api"] = self._api
        for blob_id in ("B1", "B2", "B3", "BIG", "B%2F1%20x%3F"):
            server.routes[f"/jmap/download/A1/{blob_id}/blob"] = self._download
        server.routes["/jmap/upload/A1/"] = self._upload

    def login(self, **overrides: str) -> dict[str, str]:
        values = {
            "incoming_protocol": "jmap",
            "jmap_url": f"{self.base}/jmap/session",
            "username": "agent",
            "password": PASSWORD,
            "from_address": "agent@example.test",
            "ca_certificate": self.server.ca_pem,
        }
        values.update(overrides)
        return values

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def args(self, method: str) -> dict[str, Any]:
        return next(args for name, args in self.calls if name == method)

    # --- the API ---

    def _download(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        blob_id = unquote(request.path.split("/")[4])
        self.downloads.append(blob_id)
        if blob_id in self.fail_downloads:
            handler.reply(self.fail_downloads[blob_id], b"try again later")
            return
        if blob_id not in self.blobs:
            handler.reply(404, b"")
            return
        handler.reply(200, self.blobs[blob_id], {"Content-Type": "application/octet-stream"})

    def _upload(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC or request.method != "POST":
            handler.reply(401, b"")
            return
        blob_id = f"U{len(self.uploads) + 1}"
        self.uploads.append(request.body)
        self.blobs[blob_id] = request.body
        answer = {
            "accountId": "A1",
            "blobId": blob_id,
            "type": request.headers.get("content-type"),
            "size": len(request.body),
        }
        handler.reply(201, json.dumps(answer).encode())

    def _api(self, handler: Any, request: WebRequest) -> None:
        if request.headers.get("authorization") != BASIC:
            handler.reply(401, b"")
            return
        body = json.loads(request.body)
        results: dict[str, dict[str, Any]] = {}
        responses: list[Any] = []
        for method, args, call_id in body["methodCalls"]:
            self.calls.append((method, args))
            args = self._resolve(args, results)
            answer = getattr(self, "_" + method.replace("/", "_"), None)
            if answer is None:
                responses.append(["error", {"type": "unknownMethod"}, call_id])
                continue
            if method in self.method_errors:
                responses.append(["error", {"type": self.method_errors[method]}, call_id])
                continue
            try:
                out = answer(args)
            except JmapMethodError as exc:
                responses.append(["error", {"type": exc.args[0]}, call_id])
                continue
            if isinstance(out, list):  # a method that answers more than once
                results[call_id] = out[0][1]
                responses += [[name, part, call_id] for name, part in out]
                continue
            results[call_id] = out
            responses.append([method, out, call_id])
        handler.reply(
            200, json.dumps({"methodResponses": responses, "sessionState": "s1"}).encode()
        )

    @staticmethod
    def _resolve(args: dict[str, Any], results: dict[str, dict[str, Any]]) -> dict[str, Any]:
        out = {}
        for key, value in args.items():
            if key.startswith("#"):
                assert value["path"] == "/ids"
                out[key[1:]] = results[value["resultOf"]]["ids"]
            else:
                out[key] = value
        return out

    def _Mailbox_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args.get("properties")
        items = [{k: v for k, v in m.items() if not props or k in props} for m in self.mailboxes]
        return {"accountId": "A1", "state": "s", "list": items, "notFound": []}

    def _Email_query(self, args: dict[str, Any]) -> dict[str, Any]:
        cond = args["filter"]
        found = [
            e
            for e in self.emails.values()
            if e["mailboxIds"].get(cond["inMailbox"])
            and ("notKeyword" not in cond or not e["keywords"].get(cond["notKeyword"]))
            and ("subject" not in cond or cond["subject"].lower() in e["subject"].lower())
        ]
        found.sort(key=lambda e: e["receivedAt"], reverse=True)
        ids = [e["id"] for e in found][: args.get("limit", 50)]
        return {"accountId": "A1", "ids": ids, "position": 0, "queryState": "q"}

    def _Email_get(self, args: dict[str, Any]) -> dict[str, Any]:
        props = args.get("properties")
        out, missing = [], []
        for email_id in args["ids"]:
            email = self.emails.get(email_id)
            if email is None:
                missing.append(email_id)
                continue
            item = {
                k: v for k, v in email.items() if k != "bodyValues" and (not props or k in props)
            }
            item["id"] = email_id
            if props and "bodyValues" in props:
                wanted = set()
                if args.get("fetchTextBodyValues"):
                    wanted |= {p["partId"] for p in email.get("textBody", [])}
                if args.get("fetchHTMLBodyValues"):
                    wanted |= {p["partId"] for p in email.get("htmlBody", [])}
                cap = args.get("maxBodyValueBytes") or 0
                item["bodyValues"] = {
                    pid: {
                        "value": value[:cap] if cap else value,
                        "isTruncated": bool(cap and len(value) > cap),
                        "isEncodingProblem": False,
                    }
                    for pid, value in email.get("bodyValues", {}).items()
                    if pid in wanted
                }
            out.append(item)
        return {"accountId": "A1", "state": self.state, "list": out, "notFound": missing}

    @property
    def state(self) -> str:
        return f"e{len(self.log)}"

    def _Email_changes(self, args: dict[str, Any]) -> dict[str, Any]:
        since = str(args["sinceState"])
        known = since[:1] == "e" and since[1:].isdigit() and int(since[1:]) <= len(self.log)
        if self.cannot_calculate or not known:
            raise JmapMethodError("cannotCalculateChanges")
        start = int(since[1:])
        size = self.max_changes or int(args.get("maxChanges") or 1_000)
        page = self.log[start : start + size]
        end = start + len(page)
        created = list(dict.fromkeys(i for kind, i in page if kind == "created"))
        destroyed = list(dict.fromkeys(i for kind, i in page if kind == "destroyed"))
        updated = [
            i
            for i in dict.fromkeys(i for kind, i in page if kind == "updated")
            if i not in created and i not in destroyed
        ]
        return {
            "accountId": "A1",
            "oldState": since,
            "newState": f"e{end}",
            "hasMoreChanges": end < len(self.log),
            "created": created,
            "updated": updated,
            "destroyed": destroyed,
        }

    def _SearchSnippet_get(self, args: dict[str, Any]) -> dict[str, Any]:
        found = [
            {"emailId": i, "subject": None, "preview": self.snippets.get(i)}
            for i in args["emailIds"]
        ]
        return {"accountId": "A1", "list": found, "notFound": []}

    def _Identity_get(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"accountId": "A1", "state": "s", "list": self.identities, "notFound": []}

    def _Email_import(self, args: dict[str, Any]) -> dict[str, Any]:
        created: dict[str, Any] = {}
        not_created: dict[str, Any] = {}
        for creation_id, spec in args["emails"].items():
            if "Email/import" in self.refuse:
                not_created[creation_id] = {"type": self.refuse["Email/import"]}
                continue
            email_id = f"N{len(self.emails) + 1}"
            self.log.append(("created", email_id))
            raw = self.blobs[spec["blobId"]]
            self.emails[email_id] = {
                "id": email_id,
                "blobId": spec["blobId"],
                "mailboxIds": dict(spec["mailboxIds"]),
                "keywords": dict(spec.get("keywords") or {}),
                "raw": raw,
            }
            created[creation_id] = {
                "id": email_id,
                "blobId": spec["blobId"],
                "threadId": "T1",
                "size": len(raw),
            }
        return {"accountId": "A1", "created": created or None, "notCreated": not_created or None}

    def _patch(self, email_id: str, patch: dict[str, Any]) -> None:
        email = self.emails[email_id]
        self.log.append(("updated", email_id))
        for path, value in patch.items():
            if path == "mailboxIds":
                email["mailboxIds"] = dict(value)
                continue
            field, _, key = path.partition("/")
            if value is None:
                email[field].pop(key, None)
            else:
                email[field][key] = value

    def _Email_set(self, args: dict[str, Any]) -> dict[str, Any]:
        updated: dict[str, Any] = {}
        not_updated: dict[str, Any] = {}
        destroyed: list[str] = []
        not_destroyed: dict[str, Any] = {}
        for email_id, patch in (args.get("update") or {}).items():
            if email_id not in self.emails:
                not_updated[email_id] = {"type": "notFound"}
            elif "Email/set" in self.refuse:
                not_updated[email_id] = {"type": self.refuse["Email/set"]}
            else:
                self._patch(email_id, patch)
                updated[email_id] = None
        for email_id in args.get("destroy") or []:
            if email_id not in self.emails:
                not_destroyed[email_id] = {"type": "notFound"}
            elif "Email/set" in self.refuse:
                not_destroyed[email_id] = {"type": self.refuse["Email/set"]}
            else:
                del self.emails[email_id]
                self.log.append(("destroyed", email_id))
                destroyed.append(email_id)
        return {
            "accountId": "A1",
            "oldState": "s",
            "newState": "s2",
            "updated": updated or None,
            "notUpdated": not_updated or None,
            "destroyed": destroyed or None,
            "notDestroyed": not_destroyed or None,
        }

    def _EmailSubmission_set(self, args: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        created: dict[str, Any] = {}
        not_created: dict[str, Any] = {}
        update: dict[str, Any] = {}
        destroy: list[str] = []
        for creation_id, spec in (args.get("create") or {}).items():
            if "EmailSubmission/set" in self.refuse:
                not_created[creation_id] = {"type": self.refuse["EmailSubmission/set"]}
                continue
            if spec.get("emailId") not in self.emails or spec.get("identityId") not in {
                i.get("id") for i in self.identities
            }:
                not_created[creation_id] = {"type": "invalidProperties"}
                continue
            self.submissions.append(spec)
            created[creation_id] = {"id": f"S{len(self.submissions)}", "undoStatus": "final"}
            ref = "#" + creation_id
            if ref in (args.get("onSuccessUpdateEmail") or {}):
                update[spec["emailId"]] = args["onSuccessUpdateEmail"][ref]
            if ref in (args.get("onSuccessDestroyEmail") or []):
                destroy.append(spec["emailId"])
        out: list[tuple[str, dict[str, Any]]] = [
            (
                "EmailSubmission/set",
                {
                    "accountId": "A1",
                    "created": created or None,
                    "notCreated": not_created or None,
                },
            )
        ]
        if update or destroy:
            out.append(("Email/set", self._Email_set({"update": update, "destroy": destroy})))
        return out

    # --- mails ---

    def add_raw(
        self,
        email_id: str,
        raw: bytes,
        *,
        mailbox: str = "M1",
        received: str = "2026-11-20T10:00:00Z",
    ) -> dict[str, Any]:
        """A mail the server holds as `raw`, downloadable by its blobId."""
        blob_id = f"raw-{email_id}"
        self.blobs[blob_id] = raw
        self.server.routes[f"/jmap/download/A1/{blob_id}/blob"] = self._download
        self.emails[email_id] = {
            "id": email_id,
            "blobId": blob_id,
            "size": len(raw),
            "mailboxIds": {mailbox: True},
            "keywords": {},
            "receivedAt": received,
        }
        self.log.append(("created", email_id))
        return self.emails[email_id]

    def move(self, email_id: str, mailbox: str) -> None:
        """Move a mail into `mailbox` only, as a client would."""
        self._patch(email_id, {"mailboxIds": {mailbox: True}})

    def stored(self, email_id: str) -> email.message.EmailMessage:
        msg = email.message_from_bytes(self.emails[email_id]["raw"], policy=email.policy.default)
        assert isinstance(msg, email.message.EmailMessage)
        return msg

    def add(
        self,
        email_id: str,
        *,
        subject: str = "Hello",
        mailbox: str = "M1",
        keywords: tuple[str, ...] = (),
        received: str = "2026-11-20T10:00:00Z",
        text: str | None = "Hi agent,\nplease have a look.\n",
        html: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        values: dict[str, str] = {}
        text_body: list[dict[str, Any]] = []
        html_body: list[dict[str, Any]] = []
        if text is not None:
            values["1"] = text
            text_body.append({"partId": "1", "type": "text/plain", "charset": "utf-8"})
            html_body.append({"partId": "1", "type": "text/plain", "charset": "utf-8"})
        if html is not None:
            values["2"] = html
            part = {"partId": "2", "type": "text/html", "charset": "utf-8"}
            html_body = [part]
            if text is None:
                text_body = [part]
        email = {
            "id": email_id,
            "blobId": f"raw-{email_id}",
            "mailboxIds": {mailbox: True},
            "keywords": {k: True for k in keywords},
            "size": 1234,
            "receivedAt": received,
            "sentAt": "2026-11-20T10:00:00+00:00",
            "messageId": [f"{email_id}@example.test"],
            "inReplyTo": None,
            "from": [{"name": "Alice", "email": "alice@example.com"}],
            "to": [{"name": None, "email": "agent@example.com"}],
            "cc": None,
            "replyTo": None,
            "subject": subject,
            "preview": "Hi agent, please have a look.",
            "textBody": text_body,
            "htmlBody": html_body,
            "bodyValues": values,
            "attachments": attachments or [],
        }
        self.emails[email_id] = email
        self.log.append(("created", email_id))
        return email
