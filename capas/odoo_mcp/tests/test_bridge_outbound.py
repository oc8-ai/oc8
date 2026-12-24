"""The address check in front of a direct connection.

The verdicts are compared with the core's own guard. The connections run over
real sockets: only the name lookup is faked, and a public address is dialled
at the fake Odoo on this machine.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import socket
import ssl
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpcore
import pytest
import pytest_asyncio
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from oc8.config import get_settings
from oc8.net.outbound import OutboundBlocked, guard_outbound_url

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path[:0] = [str(PLUGIN_ROOT), TESTS]

from mcp_bridge import config, module_backend, outbound, transport  # noqa: E402
from mcp_bridge.errors import (  # noqa: E402
    AddressRefused,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
)
from odoo_module_server import DB, KEY, LOGIN, Drop, FakeOdoo, Reply, Request  # noqa: E402

sys.path.remove(TESTS)
sys.path.remove(str(PLUGIN_ROOT))
_evict()

HOST = "odoo.acme.test"
PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "1.1.1.1"


# ---- verdicts ----------------------------------------------------------------

ADDRESSES = [
    "127.0.0.1",
    "0.0.0.0",
    "10.1.2.3",
    "172.16.0.9",
    "192.168.1.5",
    "100.64.0.1",
    "169.254.169.254",
    "169.254.1.1",
    "100.100.100.200",
    "192.0.2.1",
    "224.0.0.1",
    "240.0.0.1",
    "::",
    "::1",
    "fe80::1",
    "fe80::1%1",
    "fc00::7",
    "fd00:ec2::254",
    "ff02::1",
    "2001:db8::1",
    "::ffff:10.1.2.3",
    "::ffff:169.254.169.254",
    f"::ffff:{PUBLIC}",
    "64:ff9b::a01:203",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b::5db8:d822",
    "2002:a01:203::1",
    "2002:a9fe:a9fe::1",
    "2002:5db8:d822::1",
    "2001:0:a00:7::1",
    PUBLIC,
    "2606:4700:4700::1111",
    "not an address",
]
ALLOWED = [
    "",
    "10.1.0.0/16",
    " 10.1.2.3 , ,127.0.0.1/8",
    HOST,
    "ODOO.Acme.Test, 192.168.0.0/24",
    "other.acme.test",
    "0.0.0.0/0,::/0",
    "169.254.0.0/16,fd00:ec2::/32,100.100.100.200",
    "fc00::/7,64:ff9b::/96,2002::/16",
]


def _answer_with(monkeypatch: pytest.MonkeyPatch, *addresses: str) -> None:
    def lookup(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]

    monkeypatch.setattr(outbound.socket, "getaddrinfo", lookup)


def _core_allows(monkeypatch: pytest.MonkeyPatch, addresses: list[str], allowed: str) -> bool:
    monkeypatch.setattr(get_settings(), "outbound_allowed_private", allowed)
    try:
        guard_outbound_url(f"https://{HOST}", resolver=lambda _: addresses)
    except OutboundBlocked:
        return False
    return True


def _bridge_allows(monkeypatch: pytest.MonkeyPatch, addresses: list[str], allowed: str) -> bool:
    _answer_with(monkeypatch, *addresses)
    try:
        return outbound.vetted_addresses(HOST, allowed) == addresses
    except AddressRefused:
        return False


@pytest.mark.parametrize("allowed", ALLOWED)
def test_the_bridge_and_the_core_judge_addresses_alike(
    monkeypatch: pytest.MonkeyPatch, allowed: str
) -> None:
    core = {a: _core_allows(monkeypatch, [a], allowed) for a in ADDRESSES}
    assert {a: _bridge_allows(monkeypatch, [a], allowed) for a in ADDRESSES} == core
    assert core[PUBLIC]
    assert not core["169.254.169.254"]


def test_one_internal_address_among_several_refuses_them_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for addresses in ([PUBLIC, "10.1.2.3"], ["10.1.2.3", PUBLIC]):
        assert not _core_allows(monkeypatch, addresses, "")
        assert not _bridge_allows(monkeypatch, addresses, "")
        assert _bridge_allows(monkeypatch, addresses, "10.0.0.0/8")


def test_the_refusal_says_what_helps_and_names_no_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _answer_with(monkeypatch, "10.1.2.3")
    with pytest.raises(AddressRefused) as caught:
        outbound.vetted_addresses(HOST, "192.168.0.0/16")
    text = str(caught.value)
    assert "OC8_OUTBOUND_ALLOWED_PRIVATE" in text
    assert all(part not in text for part in (HOST, "acme", "10.1.2.3", "192.168"))
    # A refusal of the values or the model would be worked around record by
    # record; this one holds for every request.
    assert isinstance(caught.value, OdooUnreachable)
    assert not isinstance(caught.value, OdooRefused | WriteOutcomeUnknown)


# ---- connections -------------------------------------------------------------


class Net:
    """Names and addresses. `answers` is what the lookups of the host give,
    one after the other, the last one for good."""

    def __init__(self) -> None:
        self.answers: list[list[str]] = [[PUBLIC]]
        self.lookups: list[str] = []
        self.dialled: list[str] = []
        #: Addresses that do not answer.
        self.dead: set[str] = set()


@pytest.fixture
def net(monkeypatch: pytest.MonkeyPatch) -> Net:
    net = Net()
    resolve = socket.getaddrinfo
    dial = httpcore.AnyIOBackend.connect_tcp

    def lookup(host: Any, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        if host != HOST:
            return resolve(host, port, *args, **kwargs)
        net.lookups.append(host)
        found = net.answers.pop(0) if len(net.answers) > 1 else net.answers[0]
        if not found:
            raise socket.gaierror(socket.EAI_NONAME, f"no address for {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port or 0)) for a in found]

    async def connect(self: Any, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
        net.dialled.append(host)
        if host in net.dead:
            raise httpcore.ConnectError(f"{host} is dead")
        public = host in (PUBLIC, OTHER_PUBLIC)
        return await dial(self, "127.0.0.1" if public else host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    return net


@pytest_asyncio.fixture
async def odoo() -> AsyncIterator[FakeOdoo]:
    server = FakeOdoo()
    server.routes["/here"] = lambda r: Reply(body=b"here")
    await server.start()
    yield server
    await server.stop()


def _config(url: str) -> Any:
    return config.from_env(
        {"ODOO_URL": url, "ODOO_DB": DB, "ODOO_USER": LOGIN, "ODOO_API_KEY": KEY}
    )


def _by_name(odoo: FakeOdoo) -> str:
    return odoo.url.replace("127.0.0.1", HOST)


Connect = Callable[..., Any]


@pytest_asyncio.fixture
async def connect(odoo: FakeOdoo) -> AsyncIterator[Connect]:
    made: list[Any] = []

    def make(url: str | None = None, allowed: str = "") -> Any:
        guard = outbound.Guard(allowed)
        made.append(transport.Transport(_config(url or _by_name(odoo)), guard=guard))
        return made[-1]

    yield make
    for one in made:
        await one.aclose()


async def _send(http: Any, path: str = "/here", *, write: bool = False) -> Any:
    async with http.slot():
        return await http.send("POST", path, headers={}, content=b"x", write=write)


async def _drop_connections(odoo: FakeOdoo) -> None:
    odoo.drop_all()
    await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [False, True])
async def test_a_second_lookup_cannot_reach_an_internal_address(
    odoo: FakeOdoo, net: Net, connect: Connect, write: bool
) -> None:
    net.answers = [[PUBLIC], ["127.0.0.1"]]
    http = connect()
    assert (await _send(http)).body == b"here"
    await _drop_connections(odoo)
    with pytest.raises(AddressRefused) as caught:
        await _send(http, write=write)
    assert caught.value.__context__ is None
    assert len(odoo.requests) == 1
    assert odoo.connections == 1
    assert net.dialled == [PUBLIC]


@pytest.mark.asyncio
async def test_a_repeated_read_is_checked_again(odoo: FakeOdoo, net: Net, connect: Connect) -> None:
    net.answers = [[PUBLIC], ["127.0.0.1"]]
    http = connect()
    await _send(http)

    def drop(_: Request) -> Reply:
        raise Drop

    odoo.routes["/here"] = drop
    with pytest.raises(AddressRefused):
        await _send(http)
    assert len(odoo.requests) == 2
    assert net.dialled == [PUBLIC]


@pytest.mark.asyncio
async def test_one_lookup_per_connection_and_the_host_header_keeps_the_name(
    odoo: FakeOdoo, net: Net, connect: Connect
) -> None:
    http = connect()
    await _send(http)
    await _send(http)
    assert net.lookups == [HOST]
    assert net.dialled == [PUBLIC]
    assert {r.headers["host"] for r in odoo.requests} == {_by_name(odoo).removeprefix("http://")}


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", ["127.0.0.0/8", HOST])
async def test_an_allowed_private_address_is_reached(
    net: Net, connect: Connect, allowed: str
) -> None:
    net.answers = [["127.0.0.1"]]
    assert (await _send(connect(allowed=allowed))).body == b"here"


@pytest.mark.asyncio
async def test_an_address_typed_as_a_number_is_checked_too(
    odoo: FakeOdoo, net: Net, connect: Connect
) -> None:
    with pytest.raises(AddressRefused):
        await _send(connect(odoo.url), write=True)
    assert net.dialled == []


@pytest.mark.asyncio
async def test_the_next_checked_address_is_tried_when_one_is_dead(
    net: Net, connect: Connect
) -> None:
    net.answers = [[OTHER_PUBLIC, PUBLIC]]
    net.dead = {OTHER_PUBLIC}
    assert (await _send(connect())).body == b"here"
    assert net.dialled == [OTHER_PUBLIC, PUBLIC]
    net.dead = {OTHER_PUBLIC, PUBLIC}
    with pytest.raises(OdooUnreachable):
        await _send(connect(), write=True)


@pytest.mark.asyncio
async def test_an_unknown_name_is_unreachable_and_not_logged(
    net: Net, connect: Connect, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    http = connect()
    net.answers = [[]]
    with pytest.raises(OdooUnreachable) as caught:
        await _send(http, write=True)
    assert not isinstance(caught.value, AddressRefused)
    net.answers = [["10.1.2.3"]]
    with pytest.raises(AddressRefused):
        await _send(http, write=True)
    logged = " ".join(r.getMessage() for r in caplog.records if r.name != "asyncio")
    for text in (str(caught.value), logged):
        assert all(part not in text for part in (HOST, "10.1.2.3", DB, LOGIN, KEY))


@pytest.mark.asyncio
async def test_a_redirect_leads_nowhere(odoo: FakeOdoo, net: Net, connect: Connect) -> None:
    odoo.routes["/here"] = lambda r: Reply(302, headers={"Location": f"{odoo.url}/inside"})
    answer = await _send(connect())
    assert answer.status == 302
    assert [r.path for r in odoo.requests] == ["/here"]
    assert net.dialled == [PUBLIC]


@pytest.mark.asyncio
async def test_a_proxy_is_used_without_the_check_only(
    odoo: FakeOdoo, net: Net, connect: Connect, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.setenv(name.upper(), "http://127.0.0.1:9")
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    assert (await _send(connect())).body == b"here"
    assert net.dialled == [PUBLIC]
    unguarded = transport.Transport(_config(_by_name(odoo)), guard=None)
    try:
        with pytest.raises(OdooUnreachable):
            await _send(unguarded)
    finally:
        await unguarded.aclose()
    assert net.dialled == [PUBLIC, "127.0.0.1"]


@pytest.mark.asyncio
async def test_the_module_way_still_reaches_a_private_address(odoo: FakeOdoo) -> None:
    backend = module_backend.ModuleBackend(_config(odoo.url))
    try:
        assert await backend.call("res.partner", "create", [{}], {}, write=True) is True
    finally:
        await backend.aclose()


# ---- TLS ---------------------------------------------------------------------


def _certificate(folder: Path, name: str) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake odoo")])
    today = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(today - dt.timedelta(days=1))
        .not_valid_after(today + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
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
@pytest.mark.parametrize("certified", [HOST, "someone-else.test"])
async def test_tls_is_checked_against_the_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, net: Net, certified: str
) -> None:
    cert_file, key_file = _certificate(tmp_path, certified)
    asked: list[str | None] = []
    odoo = FakeOdoo()
    odoo.routes["/here"] = lambda r: Reply(body=b"here")
    odoo.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    odoo.tls.load_cert_chain(cert_file, key_file)
    odoo.tls.sni_callback = lambda _socket, name, _context: asked.append(name)
    await odoo.start()
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    http = transport.Transport(_config(_by_name(odoo)), guard=outbound.Guard(""))
    try:
        if certified == HOST:
            assert (await _send(http)).body == b"here"
        else:
            with pytest.raises(OdooUnreachable, match="certificate"):
                await _send(http, write=True)
            assert odoo.requests == []
    finally:
        await http.aclose()
        await odoo.stop()
    assert asked == [HOST]
    assert net.dialled == [PUBLIC]


def test_the_guard_shows_nothing_in_repr() -> None:
    assert "10.0.0.0" not in repr(outbound.Guard("10.0.0.0/8"))
