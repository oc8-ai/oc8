"""The pinned HTTPS client for JMAP and DAV: https only, every host resolved
once and guarded, credentials kept in scope, bounded bodies, no secret in
any error."""

from __future__ import annotations

import base64
import socket
import threading
import time
from collections.abc import Callable
from types import ModuleType
from typing import Any

import pytest

#: The bridge's allowlist for internal addresses (`mailbox.ALLOWLIST_ENV`).
BRIDGE_ALLOWLIST = "OC8_MCP_EMAIL_ALLOWED_PRIVATE"
#: The fake server and its requests (conftest's `FakeHttps`, `WebRequest`).
FakeHttps = Any
WebRequest = Any

PASSWORD = "Sup3r-secret_pw"
BASIC = "Basic " + base64.b64encode(f"agent:{PASSWORD}".encode()).decode()
MB = 1024 * 1024


def loopback_guard(lookups: list[str] | None = None) -> Callable[[str], list[str]]:
    """A guard that sends every name to loopback (the fake server)."""

    def guard(host: str) -> list[str]:
        if lookups is not None:
            lookups.append(host)
        return ["127.0.0.1"]

    return guard


def client(
    webclient: ModuleType, server: FakeHttps, *, host: str = "localhost", **kwargs: Any
) -> Any:
    """A client whose scope is the fake server's origin under `host`."""
    kwargs.setdefault("guard", loopback_guard())
    kwargs.setdefault("ca_certificate", server.ca_pem)
    kwargs.setdefault("scope", server.url("/", host=host))
    return webclient.WebClient(auth=("agent", PASSWORD), bearer=None, **kwargs)


def ok(body: bytes = b"{}", **headers: str) -> Callable[[Any, WebRequest], None]:
    return lambda handler, request: handler.reply(200, body, headers)


def redirect(location: str, status: int = 302) -> Callable[[Any, WebRequest], None]:
    return lambda handler, request: handler.reply(status, b"", {"Location": location})


# --- URLs -----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://dav.example.test/",
        "ftp://dav.example.test/",
        "https://user:pw@dav.example.test/",
        "https://@dav.example.test/",
        "https:///path",
        "https://dav.example.test:0/",
        "https://dav.example.test:99999/",
        "https://dav.example.test\\@evil.test/",
        "https://dav.example.test/a b",
        "https://dav.example.test/\r\nX-Injected: 1",
        "javascript:alert(1)",
        "",
        "https://2130706433/",
        "https://0x7f000001/",
        "https://0177.0.0.1/",
        "https://127.1/",
    ],
)
def test_only_plain_https_urls_pass(webclient: ModuleType, url: str) -> None:
    with pytest.raises(webclient.MailError):
        webclient.https_url(url)


def test_urls_are_normalised_and_relative_ones_resolved(webclient: ModuleType) -> None:
    https_url = webclient.https_url
    assert https_url("HTTPS://DAV.Example.TEST:443/a?b=1#frag") == "https://dav.example.test/a?b=1"
    assert https_url("https://dav.example.test:8443") == "https://dav.example.test:8443/"
    assert https_url("/x/y", base="https://dav.example.test/a/") == "https://dav.example.test/x/y"
    assert https_url("y", base="https://dav.example.test/a/") == "https://dav.example.test/a/y"
    assert https_url("#only", base="https://dav.example.test/a") == "https://dav.example.test/a"
    assert https_url("//other.test/z", base="https://dav.example.test/") == ("https://other.test/z")
    with pytest.raises(webclient.MailError, match="https"):
        https_url("http://dav.example.test/", base="https://dav.example.test/")
    assert webclient.scope_host("https://Caldav.iCloud.com:8443/x") == "caldav.icloud.com"


# --- https only, redirects ---------------------------------------------------


def test_a_plain_http_url_is_refused_before_any_connection(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    lookups: list[str] = []
    web = client(webclient, https_server, guard=loopback_guard(lookups))
    with pytest.raises(webclient.MailError, match="https"):
        web.request("GET", f"http://localhost:{https_server.port}/", max_bytes=MB)
    assert lookups == []
    assert https_server.requests == []


def test_a_redirect_to_http_is_refused(webclient: ModuleType, https_server: FakeHttps) -> None:
    https_server.routes["/start"] = redirect(f"http://localhost:{https_server.port}/end")
    https_server.routes["/end"] = ok()
    web = client(webclient, https_server)
    with pytest.raises(webclient.MailError, match="not https"):
        web.request("GET", https_server.url("/start"), max_bytes=MB, follow=5)
    assert [r.path for r in https_server.requests] == ["/start"]


@pytest.mark.parametrize(
    "target",
    [
        "127.0.0.1",
        "169.254.169.254",
        "[::1]",
        "10.0.0.5",
        "2130706433",
        "0x7f000001",
        "[::ffff:127.0.0.1]",
        "[::ffff:169.254.169.254]",
    ],
)
def test_a_redirect_to_an_internal_address_is_refused(
    webclient: ModuleType,
    https_server: FakeHttps,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    # The operator allows the server's own name only, as for a mail server
    # on the company network; the bridge's own guard checks every hop.
    monkeypatch.setenv(BRIDGE_ALLOWLIST, "localhost")
    https_server.routes["/start"] = redirect(f"https://{target}:{https_server.port}/meta")
    https_server.routes["/meta"] = ok(b"secret metadata")
    web = client(webclient, https_server, guard=None)
    with pytest.raises(webclient.MailError, match=r"not reachable|not https"):
        web.request("GET", https_server.url("/start"), max_bytes=MB, follow=5)
    assert [r.path for r in https_server.requests] == ["/start"]


def test_redirects_are_followed_up_to_the_limit(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    for i in range(7):
        https_server.routes[f"/r{i}"] = redirect(f"/r{i + 1}", 307)
    https_server.routes["/r7"] = ok(b"done")
    web = client(webclient, https_server)
    # follow=0: the redirect itself is the answer.
    first = web.request("GET", https_server.url("/r0"), max_bytes=MB)
    assert first.status == 307 and first.headers["location"] == "/r1"
    https_server.routes["/r1"] = redirect("/r7", 308)
    final = web.request("GET", https_server.url("/r0"), max_bytes=MB, follow=2)
    assert final.status == 200 and final.body == b"done"
    assert final.url == https_server.url("/r7")
    https_server.routes["/r1"] = redirect("/r2", 307)
    with pytest.raises(webclient.MailError, match="too many"):
        web.request("GET", https_server.url("/r0"), max_bytes=MB, follow=99)
    # At most five hops are followed, whatever `follow` says.
    assert [r.path for r in https_server.requests[-6:]] == [f"/r{i}" for i in range(6)]


def test_a_303_turns_a_post_into_a_get_and_307_keeps_it(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/see"] = redirect("/end", 303)
    https_server.routes["/keep"] = redirect("/end", 307)
    https_server.routes["/end"] = ok()
    web = client(webclient, https_server)
    web.request("POST", https_server.url("/see"), body=b"{}", max_bytes=MB, follow=1)
    web.request("POST", https_server.url("/keep"), body=b"{1}", max_bytes=MB, follow=1)
    ends = [(r.method, r.body) for r in https_server.requests if r.path == "/end"]
    assert ends == [("GET", b""), ("POST", b"{1}")]


# --- resolve once, TLS ------------------------------------------------------


def test_a_second_dns_answer_is_never_used(
    webclient: ModuleType, https_server: FakeHttps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge's own guard resolves `dav.example.test` once (loopback);
    a later answer pointing elsewhere is never looked up, let alone used."""
    monkeypatch.setenv(BRIDGE_ALLOWLIST, "dav.example.test")
    real = socket.getaddrinfo
    lookups: list[str] = []

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host == "dav.example.test":
            lookups.append(host)
            answer = "127.0.0.1" if len(lookups) == 1 else "192.0.2.1"
            return real(answer, *args, **kwargs)
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    https_server.routes["/a"] = redirect("/b")
    https_server.routes["/b"] = ok(b"b")
    web = client(webclient, https_server, host="dav.example.test", guard=None)
    url = https_server.url("/a", host="dav.example.test")
    assert web.request("GET", url, max_bytes=MB, follow=1).body == b"b"
    assert web.request("GET", url, max_bytes=MB, follow=1).body == b"b"
    assert lookups == ["dav.example.test"]
    assert len(https_server.requests) == 4


def test_each_new_host_on_a_redirect_is_guarded(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    lookups: list[str] = []
    https_server.routes["/a"] = redirect(https_server.url("/b", host="evil.test"))
    https_server.routes["/b"] = ok()
    web = client(webclient, https_server, guard=loopback_guard(lookups))
    web.request("GET", https_server.url("/a"), max_bytes=MB, follow=1)
    assert lookups == ["localhost", "evil.test"]


def test_a_certificate_for_another_name_is_refused(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/"] = ok()
    web = client(webclient, https_server, host="other.test")
    with pytest.raises(webclient.MailError, match="certificate could not be verified"):
        web.request("GET", https_server.url("/", host="other.test"), max_bytes=MB)
    # The right name passes, on the same address.
    assert web.request("GET", https_server.url("/"), max_bytes=MB).status == 200


def test_the_logins_ca_certificate_is_needed_for_a_private_ca(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/"] = ok()
    web = client(webclient, https_server, ca_certificate="")
    with pytest.raises(webclient.MailError, match="certificate could not be verified"):
        web.request("GET", https_server.url("/"), max_bytes=MB)


# --- credentials ------------------------------------------------------------


def test_basic_and_bearer_credentials_and_send_auth(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/"] = ok()
    client(webclient, https_server).request("GET", https_server.url("/"), max_bytes=MB)
    client(webclient, https_server).request(
        "GET", https_server.url("/"), max_bytes=MB, send_auth=False
    )
    bearer = webclient.WebClient(
        auth=None,
        bearer="tok-123",
        ca_certificate=https_server.ca_pem,
        guard=loopback_guard(),
        scope=https_server.url("/"),
    )
    bearer.request(
        "GET", https_server.url("/"), max_bytes=MB, headers={"Authorization": "Basic forged"}
    )
    sent = [r.headers.get("authorization") for r in https_server.requests]
    assert sent == [BASIC, None, "Bearer tok-123"]


def test_a_redirect_to_a_foreign_host_loses_the_credentials(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/a"] = redirect(https_server.url("/b", host="evil.test"))
    https_server.routes["/b"] = redirect(https_server.url("/c", host="dav.example.test"))
    https_server.routes["/c"] = ok()
    web = client(webclient, https_server, host="dav.example.test")
    web.request(
        "GET",
        https_server.url("/a", host="dav.example.test"),
        max_bytes=MB,
        follow=5,
        headers={"X-Caller": "1"},
    )
    sent = [
        (r.path, r.headers.get("authorization"), r.headers.get("x-caller"))
        for r in https_server.requests
    ]
    # Once dropped, the credentials and the caller's headers stay dropped for
    # the rest of the request.
    assert sent == [("/a", BASIC, "1"), ("/b", None, None), ("/c", None, None)]


def test_caller_headers_are_kept_until_a_redirect_leaves_scope(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """A client with no scope sends no credentials, but its own headers go
    with the request, and with a redirect on the same origin."""
    https_server.routes["/a"] = redirect("/b", 307)
    https_server.routes["/b"] = redirect(https_server.url("/c", host="evil.test"), 307)
    https_server.routes["/c"] = ok()
    web = client(webclient, https_server, scope="")
    web.request(
        "GET",
        https_server.url("/a"),
        max_bytes=MB,
        follow=5,
        headers={"Depth": "1", "If-Match": '"e1"'},
    )
    sent = [
        (r.path, r.headers.get("authorization"), r.headers.get("depth"), r.headers.get("if-match"))
        for r in https_server.requests
    ]
    assert sent == [("/a", None, "1", '"e1"'), ("/b", None, "1", '"e1"'), ("/c", None, None, None)]


def test_a_request_with_a_body_is_not_redirected_out_of_scope(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/a"] = redirect(https_server.url("/b", host="evil.test"), 307)
    https_server.routes["/b"] = ok()
    web = client(webclient, https_server)
    for method, body in (("POST", b"{}"), ("PUT", b"x"), ("PROPFIND", b"<x/>"), ("REPORT", None)):
        with pytest.raises(webclient.MailError, match="another server"):
            web.request(method, https_server.url("/a"), body=body, max_bytes=MB, follow=5)
    assert {r.path for r in https_server.requests} == {"/a"}
    # Without a body, GET, HEAD and PROPFIND may follow (without credentials).
    for method in ("GET", "HEAD", "PROPFIND"):
        web.request(method, https_server.url("/a"), max_bytes=MB, follow=5)
    assert [r.headers.get("authorization") for r in https_server.requests if r.path == "/b"] == [
        None
    ] * 3


def test_a_redirect_to_a_sibling_host_loses_the_credentials_unless_in_scope(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/a"] = redirect(https_server.url("/b", host="p52-dav.example.test"))
    https_server.routes["/b"] = ok()
    url = https_server.url("/a", host="dav.example.test")
    web = client(webclient, https_server, host="dav.example.test")
    web.request("GET", url, max_bytes=MB, follow=1)
    # An authenticated answer named the sibling (a DAV home set, say).
    web.extend_scope([https_server.url("/home/", host="p52-dav.example.test")])
    web.request("GET", url, max_bytes=MB, follow=1)
    sent = [r.headers.get("authorization") for r in https_server.requests]
    assert sent == [BASIC, None, BASIC, BASIC]


def test_the_credential_scope(webclient: ModuleType) -> None:
    def allows(scope: str, url: str) -> bool:
        web = webclient.WebClient(auth=("a", "b"), bearer=None, scope=scope)
        return bool(web.allows_credentials_for(url))

    # Exactly the configured origin: host and port (443 by default).
    assert allows("caldav.icloud.com", "https://caldav.icloud.com/x")
    assert allows("caldav.icloud.com", "https://CALDAV.icloud.com:443/x")
    assert allows("https://caldav.icloud.com/dav/", "https://caldav.icloud.com/other")
    assert allows("https://dav.example.test:8443/", "https://dav.example.test:8443/x")
    assert not allows("https://dav.example.test:8443/", "https://dav.example.test/x")
    assert not allows("caldav.icloud.com", "https://caldav.icloud.com:8443/x")
    assert not allows("caldav.icloud.com", "http://caldav.icloud.com/")
    # No sibling, child or parent domain.
    assert not allows("caldav.icloud.com", "https://p52-caldav.icloud.com/x")
    assert not allows("caldav.icloud.com", "https://icloud.com/")
    assert not allows("caldav.icloud.com", "https://evilicloud.com/")
    assert not allows("caldav.icloud.com", "https://icloud.com.evil.test/")
    assert not allows("example.com", "https://mail.example.com/")
    # Public suffixes, which a "same parent domain" rule would have opened.
    assert not allows("example.co.uk", "https://evil.co.uk/")
    assert not allows("alice.duckdns.org", "https://mallory.duckdns.org/")
    assert allows("10.0.0.1", "https://10.0.0.1/")
    assert not allows("10.0.0.1", "https://1.0.0.1/")
    assert not allows("", "https://anything.test/")
    web = webclient.WebClient(auth=("a", "b"), bearer=None, scope="https://jmap.example.test/")
    assert not web.allows_credentials_for("https://api.other.test/jmap/")
    web.extend_scope(["https://api.other.test/jmap/"])
    assert web.allows_credentials_for("https://api.other.test/upload/")
    assert not web.allows_credentials_for("https://api.other.test:444/upload/")
    assert not web.allows_credentials_for("https://x.api.other.test/")


# --- bounded bodies, encodings, timeouts -------------------------------------


def chunked(size: int) -> Callable[[Any, WebRequest], None]:
    def route(handler: Any, request: WebRequest) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
        left = size
        while left:
            part = min(left, 4096)
            handler.wfile.write(f"{part:x}\r\n".encode() + b"x" * part + b"\r\n")
            left -= part
        handler.wfile.write(b"0\r\n\r\n")
        handler.close_connection = True

    return route


def unknown_length(size: int) -> Callable[[Any, WebRequest], None]:
    def route(handler: Any, request: WebRequest) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"x" * size)
        handler.close_connection = True

    return route


@pytest.mark.parametrize(
    "make",
    [lambda n: ok(b"x" * n), chunked, unknown_length],
    ids=["content-length", "chunked", "unknown-length"],
)
def test_a_body_over_the_limit_is_refused(
    webclient: ModuleType, https_server: FakeHttps, make: Callable[[int], Any]
) -> None:
    https_server.routes["/fits"] = make(1000)
    https_server.routes["/big"] = make(1001)
    web = client(webclient, https_server)
    assert len(web.request("GET", https_server.url("/fits"), max_bytes=1000).body) == 1000
    with pytest.raises(webclient.MailError, match="too large"):
        web.request("GET", https_server.url("/big"), max_bytes=1000)


def test_a_lying_content_length_is_refused_before_reading(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/"] = lambda h, r: h.reply(200, b"x", {"Content-Length": str(10 * MB)})
    with pytest.raises(webclient.MailError, match="too large"):
        client(webclient, https_server).request("GET", https_server.url("/"), max_bytes=MB)


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "identity, gzip"])
def test_a_compressed_answer_is_refused_and_never_asked_for(
    webclient: ModuleType, https_server: FakeHttps, encoding: str
) -> None:
    https_server.routes["/"] = ok(b"\x1f\x8b...", **{"Content-Encoding": encoding})
    https_server.routes["/plain"] = ok(b"{}", **{"Content-Encoding": "identity"})
    web = client(webclient, https_server)
    with pytest.raises(webclient.MailError, match="compressed"):
        web.request("GET", https_server.url("/"), max_bytes=MB)
    assert web.request("GET", https_server.url("/plain"), max_bytes=MB).body == b"{}"
    assert {r.headers.get("accept-encoding") for r in https_server.requests} == {"identity"}


def test_a_server_that_does_not_answer_times_out(
    webclient: ModuleType, https_server: FakeHttps, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webclient, "TIMEOUT_SECONDS", 0.3)
    https_server.routes["/slow"] = lambda h, r: time.sleep(2)
    started = time.monotonic()
    with pytest.raises(webclient.MailError, match="did not answer in time"):
        client(webclient, https_server).request("GET", https_server.url("/slow"), max_bytes=MB)
    assert time.monotonic() - started < 1.5


def test_a_trickling_tls_handshake_is_cut_off_at_the_deadline(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """A server that answers the TLS hello one byte every 100 ms keeps every
    socket operation alive; the deadline still ends the handshake."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    stop = threading.Event()

    def serve() -> None:
        try:
            peer, _ = listener.accept()
        except OSError:
            return
        with peer:
            # A handshake record header announcing 16 KB, then a trickle.
            for byte in b"\x16\x03\x03\x40\x00" + b"\x00" * 100:
                if stop.is_set():
                    return
                try:
                    peer.sendall(bytes([byte]))
                except OSError:
                    return
                time.sleep(0.1)

    threading.Thread(target=serve, daemon=True).start()
    try:
        port = listener.getsockname()[1]
        web = client(webclient, https_server)
        started = time.monotonic()
        with pytest.raises(webclient.MailError, match="did not answer in time"):
            web.request("GET", f"https://localhost:{port}/", max_bytes=MB, deadline=0.5)
        assert time.monotonic() - started < 1.2
    finally:
        stop.set()
        listener.close()


def test_a_trickling_server_is_cut_off_at_the_deadline(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """Each byte arrives well within the socket timeout, but the whole
    request may not take longer than its deadline."""

    def trickle(handler: Any, request: WebRequest) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
        handler.wfile.flush()
        for _ in range(100):
            time.sleep(0.05)
            handler.wfile.write(b"x")
            handler.wfile.flush()
        handler.close_connection = True

    https_server.routes["/trickle"] = trickle
    web = client(webclient, https_server)
    started = time.monotonic()
    with pytest.raises(webclient.MailError, match="did not answer in time") as caught:
        web.request("GET", https_server.url("/trickle"), max_bytes=MB, deadline=0.5)
    assert time.monotonic() - started < 1.5
    assert caught.value.reason == "unreachable"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_server_that_never_completes_the_handshake_is_cut_off_at_the_deadline(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """Before TLS is up there is no socket for the deadline to shut, so the
    socket timeout itself is cut to what is left of the deadline."""
    mute = socket.socket()
    mute.bind(("127.0.0.1", 0))
    mute.listen(4)
    try:
        port = mute.getsockname()[1]
        web = client(webclient, https_server)
        started = time.monotonic()
        with pytest.raises(webclient.MailError, match="did not answer in time"):
            web.request("GET", f"https://localhost:{port}/", max_bytes=MB, deadline=0.4)
        assert time.monotonic() - started < 1.5
    finally:
        mute.close()


def test_the_deadline_covers_all_redirect_hops(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    def slow_redirect(handler: Any, request: WebRequest) -> None:
        time.sleep(0.3)
        handler.reply(307, b"", {"Location": "/hop"})

    https_server.routes["/hop"] = slow_redirect
    started = time.monotonic()
    with pytest.raises(webclient.MailError, match="did not answer in time"):
        client(webclient, https_server).request(
            "GET", https_server.url("/hop"), max_bytes=MB, follow=5, deadline=0.7
        )
    assert time.monotonic() - started < 1.2
    assert len(https_server.requests) <= 3


def test_headers_are_lower_cased_and_joined(webclient: ModuleType, https_server: FakeHttps) -> None:
    def route(handler: Any, request: WebRequest) -> None:
        handler.wfile.write(
            b"HTTP/1.1 207 Multi-Status\r\nContent-Length: 0\r\nDAV: 1\r\nDAV: calendar-access\r\n"
            b'ETag: "e1"\r\nConnection: close\r\n\r\n'
        )
        handler.close_connection = True

    https_server.routes["/"] = route
    answer = client(webclient, https_server).request(
        "PROPFIND", https_server.url("/"), max_bytes=MB, headers={"Depth": "0"}
    )
    assert answer.status == 207
    assert answer.headers["dav"] == "1, calendar-access"
    assert answer.headers["etag"] == '"e1"'
    assert https_server.requests[0].headers["depth"] == "0"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-A": "1\r\nX-Injected: 2"},
        {"Bad Name": "1"},
        {"X-A\r\n": "1"},
        {"X-A": 1},
        {"X-A": b"1"},
        {"X-A": None},
    ],
)
def test_a_header_that_could_inject_is_refused(
    webclient: ModuleType, https_server: FakeHttps, headers: dict[str, str]
) -> None:
    with pytest.raises(webclient.MailError, match="header"):
        client(webclient, https_server).request(
            "GET", https_server.url("/"), max_bytes=MB, headers=headers
        )
    assert https_server.requests == []


# --- no secrets in errors ---------------------------------------------------


def test_a_password_echoed_by_the_server_never_appears_in_an_error(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    def bad_status(handler: Any, request: WebRequest) -> None:
        handler.wfile.write(f"HTTP/1.1 {PASSWORD} {BASIC}\r\n\r\n".encode())
        handler.close_connection = True

    def bad_header(handler: Any, request: WebRequest) -> None:
        line = f"X-{PASSWORD}: {BASIC}"
        handler.wfile.write(f"HTTP/1.1 200 OK\r\n{line * 3000}\r\n\r\n".encode())
        handler.close_connection = True

    def echo(handler: Any, request: WebRequest) -> None:
        text = f"denied for {request.headers.get('authorization')} / {PASSWORD} " + "y" * 900
        handler.reply(401, text.encode())

    https_server.routes["/status"] = bad_status
    https_server.routes["/header"] = bad_header
    https_server.routes["/echo"] = echo
    https_server.routes["/redir"] = redirect(f"http://x/{PASSWORD}")
    token = BASIC.split()[1]
    web = client(webclient, https_server)
    messages: list[str] = []
    for path in ("/status", "/header", "/redir"):
        with pytest.raises(webclient.MailError) as caught:
            web.request("GET", https_server.url(path), max_bytes=MB, follow=1)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        messages.append(str(caught.value))
    answer = web.request("GET", https_server.url("/echo"), max_bytes=MB)
    error = web.server_error(answer, "The JMAP request")
    assert error.reason == "auth"
    assert "***" in str(error) and len(str(error)) < 400
    messages.append(str(error))
    for message in messages:
        assert PASSWORD not in message and token not in message, message


def test_a_host_out_of_scope_is_never_named_in_an_error(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """A redirect can put anything into a host name; only hosts in scope are
    named, any other is "another server"."""

    def guard(host: str) -> list[str]:
        if host == "localhost":
            return ["127.0.0.1"]
        raise webclient.MailError(
            f"The mail server {host} is not reachable from here.", reason="unreachable"
        )

    https_server.routes["/a"] = redirect("https://leaked-data.evil.test/")
    web = client(webclient, https_server, guard=guard)
    with pytest.raises(webclient.MailError) as caught:
        web.request("GET", https_server.url("/a"), max_bytes=MB, follow=1)
    message = str(caught.value)
    assert message == "Another server is not reachable from here."
    assert caught.value.reason == "unreachable"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_a_mixed_case_secret_in_a_host_name_is_scrubbed(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    """Host names come back lower-cased, so secrets are scrubbed ignoring
    case, even from a host in scope."""
    secret = "Tok3N-AbC"
    host = f"{secret}.evil.test"

    def guard(name: str) -> list[str]:
        if name == "localhost":
            return ["127.0.0.1"]
        raise webclient.MailError(f"The mail server {name} could not be found.")

    https_server.routes["/a"] = redirect(f"https://{host}/")
    web = client(webclient, https_server, guard=guard, secrets=[secret])
    web.extend_scope([f"https://{host}/"])
    with pytest.raises(webclient.MailError) as caught:
        web.request("GET", https_server.url("/a"), max_bytes=MB, follow=1)
    message = str(caught.value)
    assert secret.lower() not in message.lower()
    assert message == "The server ***.evil.test could not be found."


def test_encoded_forms_of_a_secret_are_scrubbed(webclient: ModuleType) -> None:
    import json
    from urllib.parse import quote, quote_plus

    password = 'p"a/ss w+rd\\x'
    web = webclient.WebClient(auth=("agent", password), bearer=None, scope="dav.example.test")
    forms = [password, json.dumps(password)[1:-1], quote(password, safe=""), quote_plus(password)]
    assert len(set(forms)) == 4
    body = " | ".join(forms).encode()
    answer = webclient.Response(400, {}, body, "https://dav.example.test/")
    message = str(web.server_error(answer, "The request"))
    for form in forms:
        assert form not in message, form
    assert message.count("***") == 4


def test_the_server_text_in_an_error_is_cleaned(webclient: ModuleType) -> None:
    web = webclient.WebClient(auth=("agent", "s3cret"), bearer=None, scope="dav.example.test")
    body = "Bad\u202e request\U000e0041 for s3cret\x07 now\u200b".encode()
    answer = webclient.Response(500, {}, body, "https://dav.example.test/")
    message = str(web.server_error(answer, "The request"))
    for char in ("\u202e", "\U000e0041", "\x07", "\u200b"):
        assert char not in message, repr(char)
    assert message == "The request failed (HTTP 500): Bad request for *** now"


def test_the_ca_certificate_is_normalised_and_checked(
    webclient: ModuleType, https_server: FakeHttps
) -> None:
    https_server.routes["/"] = ok()
    one_line = " ".join(https_server.ca_pem.splitlines())
    web = client(webclient, https_server, ca_certificate=one_line)
    assert web.request("GET", https_server.url("/"), max_bytes=MB).status == 200
    with pytest.raises(webclient.MailError, match="PEM"):
        client(webclient, https_server, ca_certificate="not a certificate")


def test_the_client_never_shows_its_secrets_in_repr(webclient: ModuleType) -> None:
    web = webclient.WebClient(auth=("agent", PASSWORD), bearer=None, scope="dav.example.test")
    assert repr(web) == "WebClient(scope='dav.example.test')"
    assert PASSWORD not in repr(web) and PASSWORD not in str(vars(web).get("_scope"))
