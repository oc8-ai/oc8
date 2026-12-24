"""The HTTP connection to Odoo, the same for every way to talk to it.

What this layer promises to the backends above it:

* A write is sent once. If no clear answer comes back it raises
  `WriteOutcomeUnknown`; every other error means nothing was written.
* A read is sent a second time only when the connection it reused turned out
  to be dead, and then on a new connection.
* At most `MAX_REQUESTS` requests run at once, each on a connection of its
  own; more of them wait. httpx itself repeats nothing here: its transport
  has no connect retries, redirects are off, and its pool picks another
  connection only before a byte was sent.
* With a `Guard`, every new connection goes to an address that was checked for
  it, and no proxy is used: a proxy would look the name up itself.
* No address, database, login or key in an error or a log line.

What an answer means, its HTTP status included, is up to the backend.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import ssl
import time
import zlib
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpcore
import httpx

from mcp_bridge.config import BridgeConfig
from mcp_bridge.errors import (
    AddressRefused,
    OdooAnswerTooLarge,
    OdooError,
    OdooNotStarted,
    OdooUnreachable,
    WriteOutcomeUnknown,
)
from mcp_bridge.outbound import Guard, vetted_addresses

MAX_REQUESTS = 8
#: Firewalls and proxies drop idle connections silently. A write on such a
#: connection would end in "outcome unknown" although it never arrived.
MAX_IDLE_SECONDS = 30.0
CONNECT_SECONDS = 10.0
#: For one request, a repeated read included. Below the 180 s after which the
#: core gives up on a tool call, so the agent gets our answer and not a timeout.
REQUEST_SECONDS = 120.0
MAX_ANSWER_BYTES = 16 * 1024 * 1024

_TOO_LARGE = (
    f"The answer from Odoo is larger than {MAX_ANSWER_BYTES // (1024 * 1024)} MiB. "
    "Ask for fewer records or fewer fields."
)

logger = logging.getLogger(__name__)
_now = time.monotonic


# httpx logs every request's URL, httpcore every connection's host. Those
# lines are dropped while this client sends; a filter does not reach child
# loggers, hence the list.
_SENDING: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "oc8_odoo_bridge_sending", default=False
)


class _DropWhileSending(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _SENDING.get()


for _name in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_name).addFilter(_DropWhileSending())


class Unusable(Exception):
    """An answer arrived but cannot be used. Carries our own wording only."""


class TooLarge(Unusable):
    """Not Odoo's fault: the caller asked for too much."""


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    body: bytes = field(repr=False)
    location: str = field(repr=False)
    retry_after: str
    cookies: dict[str, str] = field(repr=False)


class _Progress:
    """How far a request got, from httpcore's own trace events."""

    def __init__(self) -> None:
        self.new_connection = False
        self.sent = False

    async def __call__(self, event: str, info: Mapping[str, Any]) -> None:
        if event == "connection.connect_tcp.started":
            self.new_connection = True
        elif event == "http11.send_request_headers.started":
            self.sent = True


class _CheckedNetwork(httpcore.AsyncNetworkBackend):
    """Opens connections to checked addresses only. httpcore hands over the
    host name here and uses it again for TLS; nothing looks it up in between."""

    def __init__(self, guard: Guard) -> None:
        self._guard = guard
        self._tcp = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 (httpcore's signature)
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + timeout
        try:
            async with asyncio.timeout_at(end):
                addresses = await asyncio.to_thread(vetted_addresses, host, self._guard.allowed)
        except TimeoutError:
            raise httpcore.ConnectTimeout from None
        except (OSError, UnicodeError):
            raise httpcore.ConnectError from None
        failure: Exception | None = None
        for tried, address in enumerate(addresses):
            # The time left is shared out, so a dead address leaves some of it.
            left = None if end is None else (end - loop.time()) / (len(addresses) - tried)
            try:
                return await self._tcp.connect_tcp(
                    address, port, left, local_address, socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure or httpcore.ConnectError


class _CheckedTransport(httpx.AsyncHTTPTransport):
    """httpx's transport over `_CheckedNetwork`. httpx has no setting for it, so
    the pool is made here instead of in the base class. Should httpx ever keep
    its pool elsewhere, requests fail rather than go out unchecked."""

    def __init__(self, guard: Guard, tls: ssl.SSLContext, limits: httpx.Limits) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=tls,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            network_backend=_CheckedNetwork(guard),
        )


class Transport:
    """The requests of one process to one Odoo. Without a `guard` it goes
    wherever the address leads, through a proxy if the environment names one."""

    def __init__(self, config: BridgeConfig, *, guard: Guard | None) -> None:
        self._config = config
        self._guard = guard
        self._slots = asyncio.Semaphore(MAX_REQUESTS)
        tls = httpx.create_ssl_context()
        self._http = self._client(tls, keep=MAX_REQUESTS)
        #: For the one repeat of a read: when Odoo restarts, every kept
        #: connection is dead, not only the one that was tried.
        self._http_new = self._client(tls, keep=0)

    async def aclose(self) -> None:
        await self._http.aclose()
        await self._http_new.aclose()

    def _client(self, tls: ssl.SSLContext, *, keep: int) -> httpx.AsyncClient:
        limits = httpx.Limits(
            max_connections=None,  # `_slots` is the limit
            max_keepalive_connections=keep,
            keepalive_expiry=MAX_IDLE_SECONDS,
        )
        guard = self._guard
        return httpx.AsyncClient(
            verify=tls,
            limits=limits,
            # With a transport of its own the client ignores proxy variables.
            transport=None if guard is None else _CheckedTransport(guard, tls, limits),
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_SECONDS, connect=CONNECT_SECONDS),
            # Odoo hands out cookies on many answers; only the session made for
            # a password login is ever sent back, and that explicitly.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
            headers={
                "User-Agent": "oc8",
                "Accept-Encoding": "gzip",
                "X-Odoo-Database": self._config.database,
            },
        )

    @asynccontextmanager
    async def slot(self, start_by: float | None = None) -> AsyncIterator[None]:
        """Held for one request until its answer is evaluated. With `start_by`,
        a time of `time.monotonic`, `OdooNotStarted` once that has passed."""
        try:
            async with asyncio.timeout(None if start_by is None else start_by - _now()):
                await self._slots.acquire()
        except TimeoutError:
            raise OdooNotStarted from None
        try:
            # A free slot is taken without waiting, so also when time is up.
            if start_by is not None and _now() > start_by:
                raise OdooNotStarted
            yield
        finally:
            self._slots.release()

    async def send(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        content: bytes | None = None,
        write: bool = False,
    ) -> Answer:
        """One request, answer read to its end. The caller holds a slot."""
        progress = _Progress()
        quiet = _SENDING.set(True)
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                try:
                    return await self._exchange(
                        self._http, method, path, headers, content, progress
                    )
                except (httpx.NetworkError, httpx.RemoteProtocolError):
                    if write or progress.new_connection:
                        raise
                return await self._exchange(
                    self._http_new, method, path, headers, content, _Progress()
                )
        except Unusable as exc:
            failure: OdooError = OdooUnreachable(str(exc))
            if write:
                failure = WriteOutcomeUnknown()
            elif isinstance(exc, TooLarge):
                failure = OdooAnswerTooLarge(str(exc))
        except AddressRefused:
            # Only a new connection is checked, so nothing went out on it.
            failure = AddressRefused()
        except Exception as exc:
            # Not only httpx's own: a damaged TLS record, for one, comes
            # through as a bare ssl.SSLError.
            logger.info("request to Odoo failed: %s", type(exc).__name__)
            failure = _failure(exc, unknown=write and progress.sent)
        finally:
            _SENDING.reset(quiet)
        # Raised outside the except blocks, so no exception whose text can
        # name the address is chained to it.
        raise failure

    async def _exchange(
        self,
        http: httpx.AsyncClient,
        method: str,
        path: str,
        headers: dict[str, str],
        content: bytes | None,
        progress: _Progress,
    ) -> Answer:
        url = f"{self._config.url}{path}"
        async with http.stream(
            method, url, headers=headers, content=content, extensions={"trace": progress}
        ) as response:
            body = await _read_capped(response)
            return Answer(
                status=response.status_code,
                body=body,
                location=response.headers.get("location", ""),
                retry_after=response.headers.get("retry-after", "").strip(),
                cookies={c.name: c.value or "" for c in response.cookies.jar},
            )


def _failure(exc: Exception, *, unknown: bool) -> OdooError:
    if unknown:
        return WriteOutcomeUnknown()
    if isinstance(exc, httpx.ConnectError) and "CERTIFICATE_VERIFY_FAILED" in str(exc):
        return OdooUnreachable("Odoo's TLS certificate is not trusted.")
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return OdooUnreachable("Odoo did not answer in time.")
    return OdooUnreachable()


async def _read_capped(response: httpx.Response) -> bytes:
    """The decompressed body, never holding more than the cap: a few KiB of
    gzip can unpack to gigabytes, so the limit applies while unpacking."""
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise Unusable("Odoo answered in an unsupported encoding.")
    unzip = zlib.decompressobj(wbits=31) if encoding == "gzip" else None
    body = bytearray()
    received = False
    try:
        async for chunk in response.aiter_raw():
            received = True
            room = MAX_ANSWER_BYTES + 1 - len(body)
            body += unzip.decompress(chunk, room) if unzip else chunk
            if len(body) > MAX_ANSWER_BYTES:
                raise TooLarge(_TOO_LARGE)
    except zlib.error:
        raise Unusable("Odoo's answer is damaged.") from None
    if unzip and received and not unzip.eof:
        raise Unusable("Odoo's answer is incomplete.")
    return bytes(body)


async def json_of(answer: Answer) -> Any:
    """The decoded body, None when it is not JSON."""
    try:
        return await asyncio.to_thread(json.loads, answer.body)
    except (ValueError, RecursionError):
        return None
