"""The bridge's connection to Odoo's "MCP Server" module, over real sockets.

`FakeOdoo` is a small HTTP/1.1 server that speaks the module's protocol and
can misbehave on the wire: drop a connection before or after it did the work,
stay silent, or answer with rubbish. No transport is mocked, because what is
tested here is what happens on a connection.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import ipaddress
import json
import logging
import os
import random
import ssl
import sys
import time
import xmlrpc.client
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpcore._async.http11 as httpcore_http11
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge import config, module_backend  # noqa: E402
from mcp_bridge.errors import (  # noqa: E402
    OdooAccessDenied,
    OdooAnswerTooLarge,
    OdooError,
    OdooLoginRefused,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooNotConfigured,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
    readable,
)

sys.path.remove(str(PLUGIN_ROOT))
_evict()

DB = "acme-prod-db"
LOGIN = "bridge-bot@acme.test"
KEY = "0123456789abcdef0123456789abcdef01234567"
PASSWORD = "p\u00e4ss wort"
UID = 7


@dataclass
class Request:
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    connection: int

    @property
    def rpc(self) -> tuple[Any, ...]:
        return xmlrpc.client.loads(self.body, use_builtin_types=True)[0]


@dataclass
class Reply:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


class Drop(Exception):
    """Close the connection without an answer."""


class CorruptTls(Exception):
    """Answer with a TLS record that does not decrypt."""


def ok(data: Any) -> Reply:
    return Reply(body=json.dumps({"success": True, "data": data, "meta": {}}).encode())


def refused(status: int, message: str) -> Reply:
    error = {"message": message, "code": f"E{status}"}
    return Reply(status, json.dumps({"success": False, "error": error}).encode())


def rpc(value: Any) -> Reply:
    return Reply(body=xmlrpc.client.dumps((value,), methodresponse=True, allow_none=True).encode())


def fault(code: int, text: str) -> Reply:
    return Reply(body=xmlrpc.client.dumps(xmlrpc.client.Fault(code, text)).encode())


Handler = Callable[[Request], Any]


class FakeOdoo:
    """Answers like the module does; a test replaces `execute` or `routes`."""

    def __init__(self) -> None:
        self.requests: list[Request] = []
        self.connections = 0
        self.running = 0
        self.peak = 0
        self.password = PASSWORD
        self.key = KEY
        self.sessions: set[str] = set()
        self.routes: dict[str, Handler] = {
            "/mcp/auth/validate": self._validate,
            "/mcp/models": self._rest(lambda r: ok({"models": [{"model": "a.b", "name": "AB"}]})),
            "/mcp/xmlrpc/common": self._authenticate,
            "/web/session/authenticate": self._session,
            "/mcp/xmlrpc/object": lambda r: self.execute(r),
        }
        self.execute: Handler = lambda r: rpc(True)
        self.access: Handler = lambda r: ok(
            {
                "model": r.path.split("/")[3],
                "enabled": True,
                "operations": {"read": True, "create": True, "write": True, "unlink": False},
            }
        )
        self.tls: ssl.SSLContext | None = None
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    def count(self, path: str) -> int:
        return sum(r.path == path for r in self.requests)

    @property
    def executed(self) -> int:
        return self.count("/mcp/xmlrpc/object")

    @property
    def url(self) -> str:
        assert self._server is not None
        scheme = "https" if self.tls else "http"
        return f"{scheme}://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def _known(self, request: Request) -> bool:
        cookie = request.headers.get("cookie", "")
        session = dict(c.split("=", 1) for c in cookie.split("; ") if c).get("session_id")
        return request.headers.get("x-api-key") == self.key or session in self.sessions

    def _rest(self, handler: Handler) -> Handler:
        def guarded(request: Request) -> Any:
            if not self._known(request):
                return refused(401, "Authentication required.")
            return handler(request)

        return guarded

    def _validate(self, request: Request) -> Reply:
        if not self._known(request):
            return refused(401, "Authentication required.")
        return ok({"valid": True, "user_id": UID, "auth_method": "api_key"})

    def _authenticate(self, request: Request) -> Reply:
        db, login, secret, _ = request.rpc
        return rpc(UID if (db, login, secret) == (DB, LOGIN, self.password) else False)

    def _session(self, request: Request) -> Reply:
        params = json.loads(request.body)["params"]
        if params != {"db": DB, "login": LOGIN, "password": self.password}:
            return Reply(body=json.dumps({"error": {"message": "Access Denied"}}).encode())
        session = f"session-{len(self.sessions) + 1}"
        self.sessions = {session}
        return Reply(
            body=json.dumps({"result": {"uid": UID}}).encode(),
            headers={"Set-Cookie": f"session_id={session}; Path=/; HttpOnly"},
        )

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self.tls)

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        self.drop_all()

    def drop_all(self) -> None:
        for writer in self._writers:
            writer.transport.abort()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        number = self.connections
        self._writers.add(writer)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                first, *lines = head.decode("latin-1").rstrip().split("\r\n")
                method, path, _ = first.split(" ")
                headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines)}
                body = await reader.readexactly(int(headers.get("content-length", 0)))
                request = Request(method, path, headers, body, number)
                self.requests.append(request)
                self.running += 1
                self.peak = max(self.peak, self.running)
                try:
                    reply = await self._answer(request)
                finally:
                    self.running -= 1
                extra = "".join(f"{k}: {v}\r\n" for k, v in reply.headers.items())
                writer.write(
                    f"HTTP/1.1 {reply.status} X\r\nContent-Length: {len(reply.body)}\r\n"
                    f"{extra}\r\n".encode()
                    + reply.body
                )
                await writer.drain()
        except CorruptTls:
            os.write(writer.get_extra_info("socket").fileno(), b"\x17\x03\x03\x00\x20" + bytes(32))
            await asyncio.sleep(0.1)
        except (Drop, asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._writers.discard(writer)
            writer.transport.abort()

    async def _answer(self, request: Request) -> Reply:
        handler = self.routes.get(request.path)
        if handler is None and request.path.endswith("/access"):
            handler = self._rest(lambda r: self.access(r))
        if handler is None:
            return Reply(404, b"<html>Not found</html>")
        reply = handler(request)
        if isinstance(reply, Awaitable):
            reply = await reply
        assert isinstance(reply, Reply)
        return reply


@pytest_asyncio.fixture
async def odoo() -> AsyncIterator[FakeOdoo]:
    server = FakeOdoo()
    await server.start()
    yield server
    await server.stop()


def _config(url: str, **changes: str) -> Any:
    env = {
        "ODOO_URL": url,
        "ODOO_DB": DB,
        "ODOO_USER": LOGIN,
        "ODOO_PASSWORD": KEY,
        "ODOO_API_KEY": KEY,
        **changes,
    }
    return config.from_env(env)


@pytest_asyncio.fixture
async def backend(odoo: FakeOdoo) -> AsyncIterator[Any]:
    client = module_backend.ModuleBackend(_config(odoo.url))
    yield client
    await client.aclose()


@pytest_asyncio.fixture
async def password_backend(odoo: FakeOdoo) -> AsyncIterator[Any]:
    client = module_backend.ModuleBackend(
        _config(odoo.url, ODOO_PASSWORD=PASSWORD, ODOO_API_KEY=PASSWORD)
    )
    yield client
    await client.aclose()


async def _read(backend: Any, *args: Any) -> Any:
    return await backend.call("res.partner", "read", list(args), {}, write=False)


async def _write(backend: Any, *args: Any) -> Any:
    return await backend.call("res.partner", "create", list(args), {}, write=True)


async def _until(condition: Callable[[], Any]) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen within 5 s")


def _echo(request: Request) -> Reply:
    return rpc(request.rpc[5][0])


def _hang() -> Handler:
    async def handler(_: Request) -> Reply:
        await asyncio.sleep(3600)
        raise AssertionError

    return handler


def _together(count: int) -> Handler:
    """Answer nobody before `count` requests are here at the same time."""
    barrier = asyncio.Barrier(count)

    async def handler(request: Request) -> Reply:
        await asyncio.wait_for(barrier.wait(), 5)
        return _echo(request)

    return handler


# ---- what is sent and what comes back ---------------------------------------


@pytest.mark.asyncio
async def test_a_call_carries_the_login_the_method_and_the_arguments(
    odoo: FakeOdoo, backend: Any
) -> None:
    await backend.call("res.partner", "search", [[["id", ">", 1]]], {"limit": 3}, write=False)
    request = odoo.requests[-1]
    assert request.rpc == (
        DB,
        UID,
        KEY,
        "res.partner",
        "search",
        [[["id", ">", 1]]],
        {"limit": 3},
    )
    assert request.headers["x-odoo-database"] == DB
    assert request.headers["user-agent"] == "oc8"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        False,
        None,
        0,
        "",
        [],
        "2026-12-22",
        "2026-12-22 08:30:00",
        dt.datetime(2026, 12, 22, 8, 30),
        b"\x00\xff binary",
        "Zw\u00f6lf \u20ac <&> \U0001f600\nzwei",
        {"a": [False, None, {"b": 1.5}]},
    ],
)
async def test_values_survive_the_round_trip(odoo: FakeOdoo, backend: Any, value: Any) -> None:
    odoo.execute = _echo
    result = await _read(backend, value)
    assert result == value
    assert type(result) is type(value)


@pytest.mark.asyncio
async def test_values_xml_rpc_cannot_carry_are_sent_the_way_odoo_reads_them(
    odoo: FakeOdoo, backend: Any
) -> None:
    odoo.execute = _echo
    berlin = dt.timezone(dt.timedelta(hours=1))
    assert await _read(backend, dt.date(2026, 12, 22)) == "2026-12-22"
    assert await _read(backend, dt.datetime(2026, 12, 22, 9, 30, tzinfo=berlin)) == dt.datetime(
        2026, 12, 22, 8, 30
    )
    assert await _read(backend, 3_000_000_000) == 3_000_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["a\x00b", "\ud800", 2**60, {1: "x"}, object()])
async def test_a_value_that_cannot_be_sent_is_refused_before_sending(
    odoo: FakeOdoo, backend: Any, value: Any
) -> None:
    with pytest.raises(OdooRefused):
        await _write(backend, value)
    assert odoo.executed == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["../auth", "res.partner/../x", "res..partner", "a.b\n", "", "A"])
async def test_an_invented_model_name_never_becomes_a_path(
    odoo: FakeOdoo, backend: Any, model: str
) -> None:
    with pytest.raises(OdooRefused):
        await backend.check_access(model, "read")
    with pytest.raises(OdooRefused):
        await backend.call(model, "read", [], {}, write=False)
    assert odoo.requests == []


# ---- connections -------------------------------------------------------------


@pytest.mark.asyncio
async def test_three_calls_overlap(odoo: FakeOdoo, backend: Any) -> None:
    odoo.execute = _together(3)
    assert await asyncio.gather(*(_read(backend, n) for n in range(3))) == [0, 1, 2]


@pytest.mark.asyncio
async def test_at_most_eight_requests_run_and_their_connections_are_reused(
    odoo: FakeOdoo, backend: Any
) -> None:
    async def slow(request: Request) -> Reply:
        await asyncio.sleep(0.01)
        return _echo(request)

    odoo.execute = slow
    assert await asyncio.gather(*(_read(backend, n) for n in range(40))) == list(range(40))
    assert odoo.peak == 8
    assert odoo.connections <= 8


@pytest.mark.asyncio
async def test_idle_connection_is_replaced_after_30s(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ahead = 0.0
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + ahead)
    monkeypatch.setattr(httpcore_http11, "time", clock)
    await _write(backend)
    first = odoo.requests[-1].connection
    ahead = 29.0
    await _write(backend)
    assert odoo.requests[-1].connection == first
    ahead = 29.0 + 31.0
    await _write(backend)
    assert odoo.requests[-1].connection != first


@pytest.mark.asyncio
async def test_read_is_retried_once_on_dropped_connection(odoo: FakeOdoo, backend: Any) -> None:
    await _read(backend)
    old = odoo.requests[-1].connection

    def drop_old(request: Request) -> Reply:
        if request.connection == old:
            raise Drop
        return rpc("fresh")

    odoo.execute = drop_old
    assert await _read(backend) == "fresh"
    assert odoo.executed == 3

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.execute = _echo
    await _read(backend, 1)
    before = odoo.executed
    odoo.execute = drop
    with pytest.raises(OdooUnreachable):
        await _read(backend)
    assert odoo.executed == before + 2


@pytest.mark.asyncio
async def test_read_dropped_on_a_new_connection_is_not_retried(
    odoo: FakeOdoo, backend: Any
) -> None:
    await _read(backend)
    odoo.drop_all()
    await asyncio.sleep(0.05)

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.execute = drop
    with pytest.raises(OdooUnreachable):
        await _read(backend)
    assert odoo.executed == 2


@pytest.mark.asyncio
async def test_the_repeat_does_not_pick_another_dead_connection(
    odoo: FakeOdoo, backend: Any
) -> None:
    odoo.execute = _together(5)
    await asyncio.gather(*(_read(backend, n) for n in range(5)))
    old = odoo.connections

    def drop_old(request: Request) -> Reply:
        if request.connection <= old:
            raise Drop
        return rpc("fresh")

    odoo.execute = drop_old
    assert await _read(backend) == "fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_write_is_never_resent(odoo: FakeOdoo, backend: Any, warm: bool) -> None:
    await _read(backend)
    if not warm:
        odoo.drop_all()
        await asyncio.sleep(0.05)
    before = odoo.executed

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.execute = drop
    with pytest.raises(WriteOutcomeUnknown, match="first read"):
        await _write(backend)
    await asyncio.sleep(0.05)
    assert odoo.executed == before + 1


@pytest.mark.asyncio
async def test_the_write_flag_decides_not_the_method_name(odoo: FakeOdoo, backend: Any) -> None:
    await _read(backend)

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.execute = drop
    with pytest.raises(WriteOutcomeUnknown):
        await backend.call("res.partner", "read", [], {}, write=True)
    assert odoo.executed == 2


@pytest.mark.asyncio
async def test_a_write_that_never_left_is_unreachable_not_unknown(
    odoo: FakeOdoo, backend: Any
) -> None:
    await _read(backend)
    await odoo.stop()
    await asyncio.sleep(0.05)
    with pytest.raises(OdooUnreachable):
        await _write(backend)


@pytest.mark.asyncio
async def test_a_silent_odoo_ends_the_call(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _read(backend)
    monkeypatch.setattr(module_backend, "REQUEST_SECONDS", 0.2)
    odoo.execute = _hang()
    with pytest.raises(OdooUnreachable, match="in time"):
        await _read(backend)
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)
    assert odoo.executed == 3


def _certificate(folder: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake odoo")])
    today = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(today - dt.timedelta(days=1))
        .not_valid_after(today + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_file, key_file = folder / "cert.pem", folder / "key.pem"
    cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_file, key_file


@pytest.mark.asyncio
async def test_a_broken_tls_answer_leaves_a_write_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert_file, key_file = _certificate(tmp_path)
    odoo = FakeOdoo()
    odoo.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    odoo.tls.load_cert_chain(cert_file, key_file)
    await odoo.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    backend = module_backend.ModuleBackend(_config(odoo.url))

    def corrupt(_: Request) -> Reply:
        raise CorruptTls

    try:
        assert await _write(backend) is True
        odoo.execute = corrupt
        with pytest.raises(WriteOutcomeUnknown) as caught:
            await _write(backend)
        assert caught.value.__context__ is None
        assert odoo.executed == 2
        with pytest.raises(OdooUnreachable):
            await _read(backend)
    finally:
        await backend.aclose()
        await odoo.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [False, True])
async def test_nothing_unexpected_escapes_raw(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    await _read(backend)
    exchange = backend._exchange

    async def broken(*args: Any) -> Any:
        if sent:
            await exchange(*args)
        raise RuntimeError(odoo.url)

    monkeypatch.setattr(backend, "_exchange", broken)
    with pytest.raises(WriteOutcomeUnknown if sent else OdooUnreachable) as caught:
        await _write(backend)
    assert caught.value.__context__ is None
    with pytest.raises(OdooUnreachable):
        await _read(backend)


@pytest.mark.asyncio
async def test_cancelling_a_call_frees_its_slot(odoo: FakeOdoo, backend: Any) -> None:
    await _read(backend)
    odoo.execute = _hang()
    calls = [asyncio.create_task(_read(backend)) for _ in range(10)]
    await _until(lambda: odoo.running == 8)
    for call in calls:
        call.cancel()
    results = await asyncio.gather(*calls, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    odoo.execute = _together(8)
    answers = asyncio.gather(*(_read(backend, n) for n in range(8)))
    assert await asyncio.wait_for(answers, 5) == list(range(8))


@pytest.mark.asyncio
async def test_parallel_calls_with_drops_never_mix_up_answers(odoo: FakeOdoo, backend: Any) -> None:
    dice = random.Random(8)
    done: Counter[str] = Counter()

    async def flaky(request: Request) -> Reply:
        await asyncio.sleep(dice.random() / 200)
        if dice.random() < 0.2:
            raise Drop
        done[request.rpc[5][0]] += 1
        if dice.random() < 0.2:
            raise Drop
        return _echo(request)

    odoo.execute = flaky

    async def one(name: str, write: bool) -> str:
        try:
            answer = await (_write if write else _read)(backend, name)
        except WriteOutcomeUnknown:
            assert write
            return "unknown"
        except OdooUnreachable:
            assert not write
            return "lost"
        assert answer == name
        return "answered"

    outcomes: Counter[str] = Counter()
    for round_ in range(10):
        names = [(f"{'w' if n % 2 else 'r'}-{round_}-{n}", bool(n % 2)) for n in range(40)]
        results = await asyncio.gather(*(one(*name) for name in names))
        outcomes.update(results)
        for (name, write), result in zip(names, results, strict=True):
            if write:
                assert done[name] <= 1
                assert result == "unknown" or done[name] == 1
    assert outcomes["answered"] > 200
    assert outcomes["unknown"] > 0
    odoo.execute = _together(8)
    assert await asyncio.gather(*(_read(backend, n) for n in range(8))) == list(range(8))


# ---- answers that are not one ------------------------------------------------


@pytest.mark.asyncio
async def test_429_is_rate_limited(odoo: FakeOdoo, backend: Any) -> None:
    await _read(backend)
    odoo.execute = lambda r: Reply(429, b"slow down", {"Retry-After": "7"})
    for call in (_read, _write):
        with pytest.raises(OdooRateLimited, match="rate limit") as caught:
            await call(backend)
        assert caught.value.retry_after == 7
    assert odoo.executed == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 504, 524])
async def test_a_gateway_error_on_a_write_leaves_the_outcome_open(
    odoo: FakeOdoo, backend: Any, status: int
) -> None:
    odoo.execute = lambda r: Reply(status, b"<html>bad gateway</html>")
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)
    with pytest.raises(OdooUnreachable, match=str(status)):
        await _read(backend)
    assert odoo.executed == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"<html>hello</html>",
        b"<methodResponse><params>",
        b'<!DOCTYPE x [<!ENTITY a "b">]><methodResponse><params><param><value>'
        b"<string>&a;</string></value></param></params></methodResponse>",
        b"<!DOCTYPE x><methodResponse><params><param><value><int>1</int></value></param>"
        b"</params></methodResponse>",
    ],
)
async def test_unreadable_xml_is_no_answer(odoo: FakeOdoo, backend: Any, body: bytes) -> None:
    odoo.execute = lambda r: Reply(body=body)
    with pytest.raises(OdooUnreachable, match="not readable"):
        await _read(backend)
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)


@pytest.mark.asyncio
@pytest.mark.parametrize("zipped", [False, True])
async def test_an_oversized_reply_is_refused(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch, zipped: bool
) -> None:
    assert module_backend.MAX_ANSWER_BYTES == 16 * 1024 * 1024
    monkeypatch.setattr(module_backend, "MAX_ANSWER_BYTES", 200_000)
    body = rpc("x" * 5_000_000).body
    odoo.execute = lambda r: (
        Reply(body=gzip.compress(body), headers={"Content-Encoding": "gzip"})
        if zipped
        else Reply(body=body)
    )
    with pytest.raises(OdooAnswerTooLarge, match="fewer records"):
        await _read(backend)
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)


@pytest.mark.asyncio
async def test_a_compressed_reply_is_read(odoo: FakeOdoo, backend: Any) -> None:
    odoo.execute = lambda r: Reply(
        body=gzip.compress(rpc("x" * 300_000).body), headers={"Content-Encoding": "gzip"}
    )
    assert await _read(backend) == "x" * 300_000


@pytest.mark.asyncio
async def test_a_large_reply_does_not_stall_the_other_calls(odoo: FakeOdoo, backend: Any) -> None:
    rows = [{"id": n, "name": "n" * 20, "active": False} for n in range(40_000)]
    odoo.execute = lambda r: rpc(rows)
    await backend.check_access("res.partner", "read")
    decoding = asyncio.create_task(_read(backend))
    longest, last = 0.0, time.monotonic()
    while not decoding.done():
        await asyncio.sleep(0)
        if odoo.running == 0 and odoo.executed:
            longest = max(longest, time.monotonic() - last)
        last = time.monotonic()
    assert len(await decoding) == 40_000
    assert longest < 0.25


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_and_the_key_stays_here(
    odoo: FakeOdoo, backend: Any
) -> None:
    other = FakeOdoo()
    await other.start()
    try:
        for target, hint in (
            ("https://odoo.example/x", "starts with https://"),
            (f"{other.url}/x", "redirects to another address"),
        ):
            odoo.routes["/mcp/auth/validate"] = lambda r, target=target: Reply(
                301, b"", {"Location": target}
            )
            with pytest.raises(OdooUnreachable, match=hint) as caught:
                await _write(backend)
            assert "example" not in str(caught.value)
        assert other.connections == 0
    finally:
        await other.stop()


@pytest.mark.asyncio
async def test_a_missing_module_is_said_plainly(odoo: FakeOdoo, backend: Any) -> None:
    odoo.routes.clear()
    with pytest.raises(OdooUnreachable, match='"MCP Server" module does not answer'):
        await _read(backend)


# ---- refusals ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "text", "error", "message"),
    [
        (
            500,
            "Internal Server Error in MCPObjectController: Invalid field 'nope' on 'res.country'",
            OdooRefused,
            "Odoo error: Invalid field 'nope' on 'res.country'",
        ),
        (
            403,
            "Access denied by MCP for model 'ir.ui.menu' method 'read'.",
            OdooAccessDenied,
            "Access denied by MCP for model 'ir.ui.menu' method 'read'.",
        ),
        (
            500,
            "Internal Server Error in MCPObjectController: Access Denied",
            OdooLoginRefused,
            module_backend._LOGIN_REFUSED,
        ),
        (
            500,
            "Internal Server Error in MCPObjectController: Record does not exist or has been "
            "deleted.\n(Record: res.partner(5,), User: 7)",
            OdooRefused,
            "Odoo error: Record does not exist or has been deleted.\n(Record: res.partner(5,))",
        ),
    ],
)
async def test_a_fault_is_a_refusal_the_agent_can_read(
    odoo: FakeOdoo, backend: Any, code: int, text: str, error: type[Exception], message: str
) -> None:
    odoo.execute = lambda r: fault(code, text)
    for call in (_read, _write):
        with pytest.raises(error) as caught:
            await call(backend)
        assert type(caught.value) is error
        assert str(caught.value) == message


_PREFIX = "Internal Server Error in MCPObjectController: "


@pytest.mark.asyncio
@pytest.mark.parametrize("database", [DB, "sale", "order", "method", "formatted_read_group"])
@pytest.mark.parametrize(
    ("code", "text", "error"),
    [
        (
            500,
            f"{_PREFIX}type object 'sale.order' has no attribute 'formatted_read_group'",
            OdooMethodMissing,
        ),
        (
            500,
            f"{_PREFIX}The method 'sale.order.formatted_read_group' does not exist",
            OdooMethodMissing,
        ),
        (
            403,
            "Access denied by MCP for model 'sale.order' method 'formatted_read_group'.",
            OdooMethodDenied,
        ),
        (500, f"{_PREFIX}'sale.order' object has no attribute 'x_broken'", OdooRefused),
        (
            500,
            f"{_PREFIX}bad value \"The method 'sale.order.formatted_read_group' does not exist\"",
            OdooRefused,
        ),
        (
            500,
            f"{_PREFIX}The method 'sale.order.formatted_read_group' does not exist, says a "
            "customer's module",
            OdooRefused,
        ),
        (
            500,
            "Access denied by MCP for model 'sale.order' method 'formatted_read_group'.",
            OdooRefused,
        ),
        (
            403,
            "Access denied by MCP for model 'sale.order' method 'formatted_read_group_x'.",
            OdooAccessDenied,
        ),
        (
            403,
            "Access denied by MCP for model 'a.b' method 'formatted_read_group'.",
            OdooAccessDenied,
        ),
    ],
)
async def test_a_missing_method_is_recognised_whatever_the_database_is_called(
    odoo: FakeOdoo, database: str, code: int, text: str, error: type[Exception]
) -> None:
    """The name is masked in the text, so it can stand in for part of a model."""
    client = module_backend.ModuleBackend(_config(odoo.url, ODOO_DB=database))
    odoo.execute = lambda r: fault(code, text)
    with pytest.raises(OdooRefused) as caught:
        await client.call("sale.order", "formatted_read_group", [[]], {}, write=False)
    await client.aclose()
    assert type(caught.value) is error


def _too_deep() -> Any:
    value: Any = []
    for _ in range(5000):
        value = [value]
    return value


def _in_itself(value: Any) -> Any:
    value.append(value) if isinstance(value, list) else value.update(me=value)
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        None,
        object(),
        2**31,
        {1: "x"},
        _in_itself([]),
        _in_itself({}),
        "\ud800",
        _too_deep(),
    ],
    ids=["none", "object", "int", "key", "list in itself", "dict in itself", "surrogate", "deep"],
)
async def test_a_write_whose_result_odoo_could_not_send_may_have_happened(
    odoo: FakeOdoo, backend: Any, result: Any
) -> None:
    """The text comes from the real encoder, so a new wording shows up here."""
    with pytest.raises((TypeError, OverflowError, UnicodeEncodeError, RecursionError)) as raised:
        xmlrpc.client.dumps((result,), methodresponse=True).encode()
    text = f"Internal Server Error in MCPObjectController: {raised.value}"
    odoo.execute = lambda r: fault(500, text)
    with pytest.raises(WriteOutcomeUnknown):
        await _write(backend)
    with pytest.raises(OdooRefused):
        await _read(backend)


def test_readable_strips_what_the_agent_must_not_see() -> None:
    settings = _config("https://odoo.acme.test:8443/", ODOO_PASSWORD="hunter2")
    text = (
        "Sorry, Jane Doe (id=7) doesn't have 'write' access to: Contact (res.partner: 12). "
        f"See https://odoo.acme.test:8443/odoo/12?x=1 or odoo.acme.test, db {DB}, user "
        f"{LOGIN.upper()} / hunter2 / {KEY}, res.users(7,), uid=7."
    )
    shown = readable(text, settings, UID)
    for hidden in ("Jane", "id=7", "acme", "hunter2", KEY, "uid", "(7,)"):
        assert hidden not in shown
    assert "doesn't have 'write' access to: Contact (res.partner: 12)." in shown


def test_readable_keeps_the_reason_of_a_traceback_only() -> None:
    settings = _config("https://odoo.acme.test")
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/opt/odoo/http.py", line 1, in run\n    raise UserError(x)\n'
        "odoo.exceptions.UserError: The name is missing.\nPlease add one.\n"
    )
    assert readable(trace, settings) == "The name is missing.\nPlease add one."
    assert readable(f"Bad value\n\n{trace}", settings) == "Bad value"
    assert readable("Traceback (most recent call last): cut", settings) == ""
    assert len(readable("x" * 5000, settings)) < 1100


def test_readable_leaves_no_half_secret_where_a_long_text_is_cut() -> None:
    settings = _config("https://odoo.acme.test")
    for start in range(7_950, 8_001, 5):
        path = "https://odoo.acme.test/"
        text = f"No {path.ljust(start - 4, 'p')} {KEY} {'x' * 9000}"
        assert KEY[:5] not in readable(text, settings)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        " " * 60_000 + "x",
        "a" + "\t" * 60_000 + "x",
        ", " * 30_000,
        "user " * 12_000,
        "user" + " " * 60_000 + "x",
        "(id" + " " * 60_000 + "x",
        "Sorry, " * 9_000,
        "a." * 30_000 + "!",
        "Traceback (most recent call last)\n" + "a." * 30_000 + "!",
        "Traceback (most recent call last)\n" * 2_000,
        "https://" * 8_000,
        "127.0.0.1:" + "1" * 60_000 + "x",
    ],
    ids=lambda text: text.strip()[:12],
)
async def test_a_huge_refusal_does_not_stall_the_other_calls(
    odoo: FakeOdoo, backend: Any, text: str
) -> None:
    """Quadratic matching took over 10 s for texts of this size."""
    odoo.execute = lambda r: fault(500, text)
    started = time.monotonic()
    with pytest.raises(OdooRefused) as caught:
        await _read(backend)
    assert time.monotonic() - started < 2
    assert len(str(caught.value)) < 1100


def test_an_answer_shows_neither_cookie_nor_body() -> None:
    answer = module_backend._Answer(
        status=200,
        body=b"private",
        location="https://odoo.acme.test/web",
        retry_after="",
        cookies={"session_id": "s3cr3t"},
    )
    shown = repr(answer)
    assert "200" in shown
    assert all(part not in shown for part in ("private", "s3cr3t", "session_id", "acme"))


@pytest.mark.asyncio
async def test_errors_carry_no_url_or_login(
    odoo: FakeOdoo, backend: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    host = odoo.url.removeprefix("http://")
    errors: list[BaseException] = []

    async def fail(call: Awaitable[Any]) -> None:
        with pytest.raises(OdooError) as caught:
            await call
        errors.append(caught.value)

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.execute = lambda r: fault(500, f"no {odoo.url}/web {DB} {LOGIN} {KEY}")
    await fail(_read(backend))
    odoo.execute = drop
    await fail(_read(backend))
    await fail(_write(backend))
    odoo.access = lambda r: refused(403, f"{LOGIN} on {odoo.url} may not")
    await fail(backend.check_access("res.partner", "read"))
    await odoo.stop()
    await fail(_read(backend))

    texts = [repr(backend), repr(backend._config), repr(backend._login)]
    texts += [f"{r.name} {r.getMessage()} {r.exc_text}" for r in caplog.records]
    for error in errors:
        seen: BaseException | None = error
        while seen is not None:
            texts.append(f"{seen!r} {seen}")
            seen = seen.__cause__ or seen.__context__
    for text in texts:
        for hidden in (host, "127.0.0.1", DB, LOGIN, KEY):
            assert hidden not in text


# ---- access ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_operations_answer_like_the_access_check_with_the_same_request(
    odoo: FakeOdoo, backend: Any
) -> None:
    expected = {"read": True, "create": True, "write": True, "unlink": False}
    assert await backend.operations("res.partner") == expected
    await backend.check_access("res.partner", "read")
    assert odoo.count("/mcp/models/res.partner/access") == 1

    odoo.access = lambda r: ok({"model": "a.b", "enabled": False, "operations": {"read": True}})
    assert await backend.operations("a.b") == dict.fromkeys(expected, False)
    odoo.access = lambda r: refused(404, "Model 'x.y' not found in Odoo instance.")
    with pytest.raises(OdooRefused, match="not found"):
        await backend.operations("x.y")


@pytest.mark.asyncio
async def test_user_id_is_the_one_the_login_belongs_to(odoo: FakeOdoo, backend: Any) -> None:
    assert await backend.user_id() == UID


@pytest.mark.asyncio
async def test_access_is_cached_300s_and_fails_closed(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(module_backend, "_now", lambda: now)
    path = "/mcp/models/res.partner/access"
    await backend.check_access("res.partner", "read")
    await backend.check_access("res.partner", "write")
    with pytest.raises(OdooAccessDenied, match="Operation 'unlink' not allowed on model"):
        await backend.check_access("res.partner", "unlink")
    now += 299
    await backend.check_access("res.partner", "read")
    assert odoo.count(path) == 1

    now += 2
    answers: list[Reply] = [
        Reply(500, b"oops"),
        Reply(200, b"<html>"),
        ok({"model": "res.partner", "enabled": True}),
        ok({"model": "res.users", "enabled": True, "operations": {"read": True}}),
        Reply(429, b""),
    ]
    allowed = odoo.access
    for number, answer in enumerate(answers, start=2):
        odoo.access = lambda r, answer=answer: answer
        with pytest.raises(OdooError):
            await backend.check_access("res.partner", "read")
        assert odoo.count(path) == number  # neither the old answer nor the error is kept
    odoo.access = allowed
    await backend.check_access("res.partner", "read")


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", [{}, {"read": False}, {"read": "yes"}, {"read": 1}])
async def test_only_a_clear_yes_allows(
    odoo: FakeOdoo, backend: Any, operations: dict[str, Any]
) -> None:
    odoo.access = lambda r: ok({"model": "a.b", "enabled": True, "operations": operations})
    with pytest.raises(OdooAccessDenied):
        await backend.check_access("a.b", "read")


@pytest.mark.asyncio
async def test_a_model_that_is_off_or_unknown_is_named(odoo: FakeOdoo, backend: Any) -> None:
    off = "Access denied: Model 'a.b' is not enabled for MCP access."
    odoo.access = lambda r: refused(403, "Model 'a.b' not enabled for MCP access.")
    with pytest.raises(OdooAccessDenied) as caught:
        await backend.check_access("a.b", "read")
    assert str(caught.value) == off
    odoo.access = lambda r: ok({"model": "a.b", "enabled": False, "operations": {"read": True}})
    with pytest.raises(OdooAccessDenied) as caught:
        await backend.check_access("a.b", "read")
    assert str(caught.value) == off
    odoo.access = lambda r: refused(404, "Model 'x.y' not found in Odoo instance.")
    with pytest.raises(OdooRefused, match=r"^Model 'x\.y' not found in Odoo instance\.$"):
        await backend.check_access("x.y", "read")


@pytest.mark.asyncio
async def test_concurrent_checks_share_one_request_even_when_one_is_cancelled(
    odoo: FakeOdoo, backend: Any
) -> None:
    allowed, gate = odoo.access, asyncio.Event()

    async def slow(request: Request) -> Reply:
        await gate.wait()
        reply: Reply = allowed(request)
        return reply

    odoo.access = slow
    checks = [
        asyncio.create_task(backend.check_access("res.partner", op))
        for op in ("read", "write", "create")
    ]
    await _until(lambda: odoo.running and odoo.requests[-1].path.endswith("/access"))
    checks[0].cancel()
    await asyncio.sleep(0.01)
    gate.set()
    results = await asyncio.gather(*checks, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert results[1:] == [None, None]
    assert odoo.count("/mcp/models/res.partner/access") == 1
    assert odoo.count("/mcp/auth/validate") == 1


@pytest.mark.asyncio
async def test_a_check_nobody_waits_for_is_stopped(odoo: FakeOdoo, backend: Any) -> None:
    allowed = odoo.access
    odoo.access = _hang()
    check = asyncio.create_task(backend.check_access("res.partner", "read"))
    await _until(lambda: odoo.count("/mcp/models/res.partner/access"))
    check.cancel()
    await asyncio.gather(check, return_exceptions=True)
    odoo.access = allowed
    await asyncio.wait_for(backend.check_access("res.partner", "read"), 5)
    assert backend._slots._value == module_backend.MAX_REQUESTS


@pytest.mark.asyncio
async def test_models_lists_what_the_module_enabled(backend: Any) -> None:
    assert await backend.models() == [{"model": "a.b", "name": "AB"}]


# ---- login -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_key_login_asks_once_for_many_calls(odoo: FakeOdoo, backend: Any) -> None:
    await asyncio.gather(*(_read(backend) for _ in range(5)))
    assert odoo.count("/mcp/auth/validate") == 1
    assert odoo.count("/mcp/xmlrpc/common") == 0
    await backend.models()
    assert "cookie" not in odoo.requests[-1].headers


@pytest.mark.asyncio
async def test_password_login_uses_the_password_and_a_session(
    odoo: FakeOdoo, password_backend: Any
) -> None:
    await password_backend.check_access("res.partner", "read")
    request = odoo.requests[-1]
    assert request.headers["cookie"] == "session_id=session-1"
    assert "x-api-key" not in request.headers
    await _read(password_backend)
    assert odoo.requests[-1].rpc[1:3] == (UID, PASSWORD)


@pytest.mark.asyncio
async def test_a_password_that_looks_like_a_key_is_tried_as_one_first(odoo: FakeOdoo) -> None:
    odoo.password = "hunter2"
    client = module_backend.ModuleBackend(
        _config(odoo.url, ODOO_PASSWORD="hunter2", ODOO_API_KEY="hunter2")
    )
    try:
        assert await client.models()
    finally:
        await client.aclose()
    assert [r.path for r in odoo.requests] == [
        "/mcp/auth/validate",
        "/mcp/xmlrpc/common",
        "/web/session/authenticate",
        "/mcp/models",
    ]


@pytest.mark.asyncio
async def test_an_expired_session_is_renewed_once(odoo: FakeOdoo, password_backend: Any) -> None:
    await password_backend.models()
    odoo.sessions.clear()
    await asyncio.gather(*(password_backend.models() for _ in range(4)))
    assert odoo.count("/web/session/authenticate") == 2

    odoo.routes["/mcp/models"] = lambda r: refused(401, "Authentication required.")
    before = odoo.count("/mcp/models")
    with pytest.raises(OdooLoginRefused, match="refused the login"):
        await password_backend.models()
    assert odoo.count("/mcp/models") == before + 2


@pytest.mark.asyncio
async def test_a_late_401_does_not_throw_away_the_renewed_session(
    odoo: FakeOdoo, password_backend: Any
) -> None:
    await password_backend.models()
    odoo.sessions.clear()
    listed, renewed = odoo.routes["/mcp/models"], asyncio.Event()
    asked = 0

    async def second_401_comes_late(request: Request) -> Reply:
        nonlocal asked
        asked += 1
        reply: Reply = listed(request)
        if asked == 2:
            await asyncio.wait_for(renewed.wait(), 5)
        elif asked == 3:
            renewed.set()
        return reply

    odoo.routes["/mcp/models"] = second_401_comes_late
    await asyncio.gather(password_backend.models(), password_backend.models())
    assert odoo.count("/web/session/authenticate") == 2


@pytest.mark.asyncio
async def test_cookies_odoo_hands_out_are_not_sent_back(odoo: FakeOdoo, backend: Any) -> None:
    odoo.execute = lambda r: Reply(
        body=rpc(1).body, headers={"Set-Cookie": "session_id=someone; Path=/"}
    )
    await _read(backend)
    await _read(backend)
    assert "cookie" not in odoo.requests[-1].headers


@pytest.mark.asyncio
async def test_a_wrong_secret_is_not_hammered(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(module_backend, "_now", lambda: now)
    odoo.key = "another"
    for _ in range(5):
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await _read(backend)
    assert odoo.count("/mcp/xmlrpc/common") == 1
    assert odoo.executed == 0
    now += 61
    odoo.key = KEY
    assert await _read(backend) is True


def _checks_the_secret(odoo: FakeOdoo, known: Callable[[], str]) -> Handler:
    def handler(request: Request) -> Reply:
        if request.rpc[2] != known():
            return fault(500, "Internal Server Error in MCPObjectController: Access Denied")
        return rpc(True)

    return handler


@pytest.mark.asyncio
async def test_a_revoked_key_is_not_hammered(
    odoo: FakeOdoo, backend: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(module_backend, "_now", lambda: now)
    odoo.execute = _checks_the_secret(odoo, lambda: odoo.key)
    await _write(backend)
    odoo.key = "another"
    asked = len(odoo.requests)
    for call in (_write, _read) * 10:
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await call(backend)
    with pytest.raises(OdooLoginRefused, match="refused the login"):
        await backend.models()
    assert len(odoo.requests) == asked + 1
    now += 61
    odoo.key = KEY
    assert await _write(backend) is True


@pytest.mark.asyncio
async def test_a_changed_password_is_not_hammered(odoo: FakeOdoo, password_backend: Any) -> None:
    odoo.execute = _checks_the_secret(odoo, lambda: odoo.password)
    await _read(password_backend)
    odoo.password = "changed"
    asked = len(odoo.requests)
    for _ in range(20):
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await _read(password_backend)
    assert len(odoo.requests) == asked + 1


@pytest.mark.asyncio
async def test_calls_waiting_for_a_slot_do_not_send_a_refused_login(
    odoo: FakeOdoo, backend: Any
) -> None:
    await _read(backend)
    odoo.key = "another"
    odoo.execute = _checks_the_secret(odoo, lambda: odoo.key)
    before = odoo.executed
    results = await asyncio.gather(*(_read(backend) for _ in range(40)), return_exceptions=True)
    assert all(isinstance(r, OdooAccessDenied) for r in results)
    assert odoo.executed - before <= module_backend.MAX_REQUESTS


@pytest.mark.asyncio
async def test_a_rest_401_for_a_key_ends_the_login(odoo: FakeOdoo, backend: Any) -> None:
    await backend.models()
    odoo.key = "another"
    asked = len(odoo.requests)
    for _ in range(20):
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await backend.models()
        with pytest.raises(OdooLoginRefused, match="refused the login"):
            await backend.check_access("res.partner", "read")
    assert len(odoo.requests) == asked + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "text"),
    [
        (403, "Access denied by MCP for model 'ir.ui.menu' method 'read'."),
        (
            500,
            "Internal Server Error in MCPObjectController: Sorry, Jane Doe (id=7) doesn't have "
            "'write' access to:\n- Contact (res.partner)",
        ),
        (500, "Internal Server Error in MCPObjectController: Access Denied by record rules"),
    ],
)
async def test_a_missing_right_does_not_end_the_login(
    odoo: FakeOdoo, backend: Any, code: int, text: str
) -> None:
    odoo.execute = lambda r: fault(code, text)
    for call in (_read, _write):
        with pytest.raises(OdooRefused) as caught:
            await call(backend)
        assert "refused the login" not in str(caught.value)
    odoo.execute = lambda r: rpc(True)
    assert await _read(backend) is True
    assert odoo.count("/mcp/auth/validate") == 1


# ---- settings ----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.20:8069",
        "http://odoo.lan/",
        " https://odoo.acme.test/ ",
        "http://[::1]:8069",
    ],
)
def test_private_and_plain_http_addresses_are_accepted(url: str) -> None:
    assert _config(url).url == url.strip().rstrip("/")


@pytest.mark.parametrize(
    "changes",
    [
        {"ODOO_URL": ""},
        {"ODOO_URL": "odoo.acme.test"},
        {"ODOO_URL": "ftp://odoo.acme.test"},
        {"ODOO_URL": "https://"},
        {"ODOO_URL": "https://odoo.acme.test:port"},
        {"ODOO_URL": "https://me:hunter2@odoo.acme.test"},
        {"ODOO_URL": "https://odoo.acme.test/?db=x"},
        {"ODOO_DB": " "},
        {"ODOO_DB": "a\nb"},
        {"ODOO_PASSWORD": "", "ODOO_API_KEY": ""},
    ],
)
def test_unusable_settings_are_refused_without_naming_them(changes: dict[str, str]) -> None:
    with pytest.raises(OdooNotConfigured) as caught:
        _config("https://odoo.acme.test", **changes)
    assert "acme" not in str(caught.value)
    assert caught.value.__context__ is None


def test_the_settings_show_nothing_in_repr() -> None:
    shown = repr(_config("https://odoo.acme.test"))
    assert all(part not in shown for part in ("acme", DB, LOGIN, KEY))


def test_the_bridge_does_not_import_the_core() -> None:
    for source in (PLUGIN_ROOT / "mcp_bridge").glob("*.py"):
        assert "oc8." not in "".join(
            line for line in source.read_text().splitlines() if "import" in line
        )
