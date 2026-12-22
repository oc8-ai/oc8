"""Odoo through the customer's "MCP Server" module.

The module offers two things: REST answers under `/mcp/` (who am I, which
models are enabled, what may be done with one) and Odoo's `execute_kw` over
XML-RPC under `/mcp/xmlrpc/`. It checks its own allow-list on both.

What this layer promises to the tools above it:

* A write is sent once. If no clear answer comes back it raises
  `WriteOutcomeUnknown`; every other error means nothing was written.
* A read is sent a second time only when the connection it reused turned out
  to be dead, and then on a new connection.
* At most `MAX_REQUESTS` requests run at once, each on a connection of its
  own; more of them wait. httpx itself repeats nothing here: its transport
  has no connect retries, redirects are off, and its pool picks another
  connection only before a byte was sent.
* No address, database, login or key in an error or a log line.
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import json
import logging
import re
import time
import xmlrpc.client
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, Literal, Protocol, TypeGuard, get_args
from urllib.parse import urlsplit

import httpx
from defusedxml.xmlrpc import DefusedExpatParser

from mcp_bridge.config import BridgeConfig
from mcp_bridge.errors import (
    OdooAccessDenied,
    OdooAnswerTooLarge,
    OdooError,
    OdooLoginRefused,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooNotStarted,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
    readable,
    stated_reason,
)

Operation = Literal["read", "write", "create", "unlink"]
OPERATIONS: tuple[Operation, ...] = get_args(Operation)

MAX_REQUESTS = 8
#: Firewalls and proxies drop idle connections silently. A write on such a
#: connection would end in "outcome unknown" although it never arrived.
MAX_IDLE_SECONDS = 30.0
CONNECT_SECONDS = 10.0
#: For one request, a repeated read included. Below the 180 s after which the
#: core gives up on a tool call, so the agent gets our answer and not a timeout.
REQUEST_SECONDS = 120.0
MAX_ANSWER_BYTES = 16 * 1024 * 1024
ACCESS_SECONDS = 300.0
#: Odoo locks a login after a few wrong attempts, so a refused one is not
#: tried again right away.
REFUSED_LOGIN_SECONDS = 60.0

_VALIDATE = "/mcp/auth/validate"
_MODELS = "/mcp/models"
_COMMON = "/mcp/xmlrpc/common"
_OBJECT = "/mcp/xmlrpc/object"
_SESSION = "/web/session/authenticate"

_MODEL_NAME = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*")
_METHOD_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
_HEADER_SAFE = re.compile(r"[\x21-\x7e]+")
#: Characters XML 1.0 cannot carry, not even escaped.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
#: Python's XML-RPC encoder, which Odoo runs on the result: the method itself
#: is done by then, so a write may well have been carried out.
_ANSWER_NOT_SENDABLE = re.compile(
    r"cannot marshal |int exceeds XML-RPC limits|dictionary key must be string"
    r"|maximum recursion depth exceeded|surrogates not allowed"
)

_MODULE_MISSING = (
    'The "MCP Server" module does not answer in this Odoo. Install it in Odoo, or '
    "check the address and the database name of the Odoo login in oc8."
)
_LOGIN_REFUSED = "Odoo refused the login. Check the user name and the API key or password in oc8."
_USE_HTTPS = (
    "Odoo only answers over https. Change the address of the Odoo login in oc8 so that it "
    "starts with https://."
)
_REDIRECTED = (
    "Odoo redirects to another address, which is not followed. Enter the address Odoo "
    "really runs at in the Odoo login in oc8."
)
_TOO_LARGE = (
    f"The answer from Odoo is larger than {MAX_ANSWER_BYTES // (1024 * 1024)} MiB. "
    "Ask for fewer records or fewer fields."
)

logger = logging.getLogger(__name__)
_now = time.monotonic


class Backend(Protocol):
    """One way to reach Odoo. The tools know nothing else about it.

    `call` returns what the method returned, as Python values: Odoo's `false`
    stays `False`. With `start_by`, a time of `time.monotonic`, it raises
    `OdooNotStarted` instead of sending the request any later. It leaves the
    allow-list to the other side; tools ask `check_access` first, which
    returns when the operation is allowed and raises in every other case, also
    when it could not find out. `operations` answers the same question for all
    four at once, without raising for a "no". `enabled_models` are the names in
    `models`, remembered as long as the answers on access are. `user_id` is the login's own
    record in `res.users`. `record_url` is where a person opens a record,
    `download_url` where they get a file: `path` is the id of an attachment or
    `model/id/field`.
    `check_sendable` raises for values `call` would refuse to send, so a
    series of writes can be checked beforehand.
    """

    async def call(
        self,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        write: bool,
        start_by: float | None = None,
    ) -> Any: ...

    async def check_access(self, model: str, operation: Operation) -> None: ...

    async def operations(self, model: str) -> dict[Operation, bool]: ...

    async def models(self) -> list[dict[str, Any]]: ...

    async def enabled_models(self) -> frozenset[str]: ...

    async def user_id(self) -> int: ...

    def record_url(self, model: str, record_id: int) -> str: ...

    def download_url(self, path: str) -> str: ...

    async def check_sendable(self, values: Any) -> None: ...

    async def aclose(self) -> None: ...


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


class _Unusable(Exception):
    """An answer arrived but cannot be used. Carries our own wording only."""


class _TooLarge(_Unusable):
    """Not Odoo's fault: the caller asked for too much."""


@dataclass(frozen=True, slots=True)
class _Answer:
    status: int
    body: bytes = field(repr=False)
    location: str = field(repr=False)
    retry_after: str
    cookies: dict[str, str] = field(repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class _Login:
    uid: int
    secret: str
    #: What the REST endpoints accept: the API key, or a session cookie.
    headers: dict[str, str]
    is_session: bool


@dataclass(frozen=True, slots=True)
class _Access:
    expires: float
    enabled: bool
    operations: dict[str, Any]


@dataclass(slots=True)
class _Shared:
    task: asyncio.Task[Any]
    waiting: int = 0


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


class ModuleBackend:
    """`Backend` over the "MCP Server" module. One per process."""

    def __init__(self, config: BridgeConfig) -> None:
        self._config = config
        self._slots = asyncio.Semaphore(MAX_REQUESTS)
        tls = httpx.create_ssl_context()
        self._http = self._client(tls, keep=MAX_REQUESTS)
        #: For the one repeat of a read: when Odoo restarts, every kept
        #: connection is dead, not only the one that was tried.
        self._http_new = self._client(tls, keep=0)
        self._login: _Login | None = None
        self._password_only = False
        self._login_refused_until = 0.0
        self._login_refusal = ""
        self._access: dict[str, _Access] = {}
        self._enabled: frozenset[str] = frozenset()
        self._enabled_until = 0.0
        self._shared: dict[str, _Shared] = {}

    def _client(self, tls: Any, *, keep: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            verify=tls,
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_SECONDS, connect=CONNECT_SECONDS),
            limits=httpx.Limits(
                max_connections=None,  # `_slots` is the limit
                max_keepalive_connections=keep,
                keepalive_expiry=MAX_IDLE_SECONDS,
            ),
            # Odoo hands out cookies on many answers; only the session made for
            # a password login is ever sent back, and that explicitly.
            cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])),
            headers={
                "User-Agent": "oc8",
                "Accept-Encoding": "gzip",
                "X-Odoo-Database": self._config.database,
            },
        )

    # ---- what the tools use --------------------------------------------------

    async def call(
        self,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        write: bool,
        start_by: float | None = None,
    ) -> Any:
        """Run `model.method` as the login. `write` says whether it can change
        anything; that alone decides if a dropped request may be repeated."""
        _check_model_name(model)
        if not _METHOD_NAME.fullmatch(method):
            raise OdooRefused("This is not a valid Odoo method name.")
        login = await self._logged_in()
        params = (self._config.database, login.uid, login.secret, model, method, args, kwargs)
        return await self._xmlrpc(
            _OBJECT,
            "execute_kw",
            params,
            write=write,
            login=login,
            target=(model, method),
            start_by=start_by,
        )

    async def check_access(self, model: str, operation: Operation) -> None:
        access = await self._access_to(model)
        if not access.enabled:
            raise _not_enabled(model)
        if access.operations.get(operation) is not True:
            raise OdooAccessDenied(
                f"Access denied: Operation '{operation}' not allowed on model '{model}'"
            )

    async def operations(self, model: str) -> dict[Operation, bool]:
        access = await self._access_to(model)
        return {o: access.enabled and access.operations.get(o) is True for o in OPERATIONS}

    async def user_id(self) -> int:
        return (await self._logged_in()).uid

    def record_url(self, model: str, record_id: int) -> str:
        return f"{self._config.url}/odoo/{model}/{record_id}"

    def download_url(self, path: str) -> str:
        return f"{self._config.url}/web/content/{path}?download=true"

    async def check_sendable(self, values: Any) -> None:
        await asyncio.to_thread(_encode, "execute_kw", (values,))

    async def models(self) -> list[dict[str, Any]]:
        """The enabled models, `{"model", "name"}` each."""
        models = (await self._rest(_MODELS)).get("models")
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise OdooUnreachable("Odoo's list of models is not readable.")
        return models

    async def enabled_models(self) -> frozenset[str]:
        if self._enabled_until <= _now():
            await self._once("enabled models", self._fetch_enabled_models)
        return self._enabled

    async def _fetch_enabled_models(self) -> None:
        asked = _now()
        self._enabled = frozenset(str(m.get("model")) for m in await self.models())
        self._enabled_until = asked + ACCESS_SECONDS

    async def aclose(self) -> None:
        for shared in list(self._shared.values()):
            shared.task.cancel()
        await self._http.aclose()
        await self._http_new.aclose()

    # ---- access --------------------------------------------------------------

    async def _access_to(self, model: str) -> _Access:
        _check_model_name(model)
        access = self._access.get(model)
        if access is None or access.expires <= _now():
            access = await self._once(f"access {model}", lambda: self._fetch_access(model))
        return access

    async def _fetch_access(self, model: str) -> _Access:
        asked = _now()
        try:
            data = await self._rest(f"{_MODELS}/{model}/access")
        except OdooAccessDenied as exc:
            if "not enabled" in str(exc):
                raise _not_enabled(model) from None
            raise
        operations = data.get("operations")
        if data.get("model") != model or not isinstance(operations, dict):
            raise OdooAccessDenied(f"Access to model '{model}' could not be checked.")
        access = _Access(asked + ACCESS_SECONDS, data.get("enabled") is True, operations)
        self._access[model] = access
        return access

    async def _once(self, key: str, work: Callable[[], Awaitable[Any]]) -> Any:
        """Let everyone who wants the same thing now wait for one request. A
        cancelled caller leaves the others alone; the last one stops it."""
        shared = self._shared.get(key)
        if shared is None:
            shared = _Shared(asyncio.ensure_future(work()))
            self._shared[key] = shared

            def forget(_: object, mine: _Shared = shared) -> None:
                if self._shared.get(key) is mine:
                    del self._shared[key]

            shared.task.add_done_callback(forget)
        shared.waiting += 1
        try:
            return await asyncio.shield(shared.task)
        finally:
            shared.waiting -= 1
            if not shared.waiting and not shared.task.done():
                del self._shared[key]
                shared.task.cancel()

    # ---- login ---------------------------------------------------------------

    async def _logged_in(self) -> _Login:
        if self._login is not None:
            return self._login
        login: _Login = await self._once("login", self._log_in)
        return login

    async def _log_in(self) -> _Login:
        if self._login_refused_until > _now():
            raise OdooLoginRefused(self._login_refusal)
        try:
            login = None if self._password_only else await self._key_login()
            if login is None:
                login = await self._password_login()
                self._password_only = True
        except OdooAccessDenied as exc:
            self._login_refused_until = _now() + REFUSED_LOGIN_SECONDS
            self._login_refusal = str(exc)
            raise OdooLoginRefused(str(exc)) from None
        self._login = login
        return login

    def _refuse(self, login: _Login) -> None:
        """Odoo no longer takes this login: a revoked key, a changed password.
        Forget it and hold back, unless someone has already logged in anew."""
        if self._login is login:
            self._login = None
            self._login_refused_until = _now() + REFUSED_LOGIN_SECONDS
            self._login_refusal = _LOGIN_REFUSED

    async def _key_login(self) -> _Login | None:
        """None when the secret is not an API key."""
        key = self._config.api_key
        if not _HEADER_SAFE.fullmatch(key):
            return None
        headers = {"X-API-Key": key}
        async with self._slot():
            answer = await self._send("GET", _VALIDATE, headers=headers)
        if answer.status == 401:
            return None
        data = await self._rest_data(answer)
        uid = data.get("user_id")
        if data.get("valid") is not True or not _is_id(uid):
            raise OdooLoginRefused(_LOGIN_REFUSED)
        return _Login(uid, key, headers, is_session=False)

    async def _password_login(self) -> _Login:
        """The XML-RPC endpoint takes the password itself, the REST endpoints
        want the cookie of a web session."""
        config = self._config
        password = config.password or config.api_key
        if not config.login:
            raise OdooLoginRefused(_LOGIN_REFUSED)
        uid = await self._xmlrpc(
            _COMMON, "authenticate", (config.database, config.login, password, {}), write=False
        )
        if not _is_id(uid):
            raise OdooLoginRefused(_LOGIN_REFUSED)
        params = {"db": config.database, "login": config.login, "password": password}
        async with self._slot():
            answer = await self._send(
                "POST",
                _SESSION,
                headers={"Content-Type": "application/json"},
                content=json.dumps({"jsonrpc": "2.0", "method": "call", "params": params}).encode(),
            )
        self._check_status(answer, write=False)
        body = await _json(answer)
        result = body.get("result") if isinstance(body, dict) else None
        session_uid = result.get("uid") if isinstance(result, dict) else None
        if session_uid != uid or "session_id" not in answer.cookies:
            raise OdooLoginRefused(
                "Odoo did not open a session for this password. If the user signs in with a "
                "second factor, use an API key instead."
            )
        # All of its cookies: a load balancer's keeps us at the server that
        # knows the session.
        cookie = "; ".join(f"{name}={value}" for name, value in answer.cookies.items())
        return _Login(uid, password, {"Cookie": cookie}, is_session=True)

    # ---- REST ----------------------------------------------------------------

    async def _rest(self, path: str) -> dict[str, Any]:
        login = await self._logged_in()
        async with self._slot(login):
            answer = await self._send("GET", path, headers=login.headers)
            if answer.status != 401 or not login.is_session:
                return await self._rest_data(answer, login)
        if self._login is login:  # else someone has already renewed it
            self._login = None
        login = await self._logged_in()
        async with self._slot(login):
            answer = await self._send("GET", path, headers=login.headers)
            return await self._rest_data(answer, login)

    async def _rest_data(self, answer: _Answer, login: _Login | None = None) -> dict[str, Any]:
        """The `data` of a module answer; its errors carry a `code` like E403."""
        body = await _json(answer) if answer.status not in range(300, 400) else None
        error = body.get("error") if isinstance(body, dict) else None
        if answer.status != 429 and isinstance(error, dict) and error.get("code"):
            if answer.status == 401:
                if login is not None and not login.is_session:
                    self._refuse(login)
                raise OdooLoginRefused(_LOGIN_REFUSED)
            uid = login.uid if login is not None else None
            message = readable(str(error.get("message") or ""), self._config, uid)
            if answer.status == 403:
                raise OdooAccessDenied(message)
            if answer.status < 500:
                raise OdooRefused(message)
        self._check_status(answer, write=False)
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(body, dict) or body.get("success") is not True:
            data = None
        if not isinstance(data, dict):
            raise OdooUnreachable(_MODULE_MISSING)
        return data

    # ---- XML-RPC -------------------------------------------------------------

    async def _xmlrpc(
        self,
        path: str,
        method: str,
        params: tuple[Any, ...],
        *,
        write: bool,
        login: _Login | None = None,
        target: tuple[str, str] | None = None,
        start_by: float | None = None,
    ) -> Any:
        content = await asyncio.to_thread(_encode, method, params)
        async with self._slot(login, start_by):
            answer = await self._send(
                "POST", path, headers={"Content-Type": "text/xml"}, content=content, write=write
            )
            self._check_status(answer, write=write)
            try:
                return await asyncio.to_thread(_decode, answer.body)
            except xmlrpc.client.Fault as fault:
                refusal = self._refusal(fault, write=write, login=login, target=target)
            except _Unusable as exc:
                refusal = WriteOutcomeUnknown() if write else OdooUnreachable(str(exc))
        raise refusal

    def _refusal(
        self,
        fault: xmlrpc.client.Fault,
        *,
        write: bool,
        login: _Login | None,
        target: tuple[str, str] | None,
    ) -> OdooError:
        text = str(fault.faultString)
        if write and _ANSWER_NOT_SENDABLE.search(text):
            return WriteOutcomeUnknown()
        if fault.faultCode == 429:
            return OdooRateLimited()
        message = readable(text, self._config, login.uid if login is not None else None)
        # Exactly Odoo's words for a wrong key or password. A missing right and
        # the module's own allow-list say more, and leave the login alone.
        if message == "Access Denied":
            if login is not None:
                self._refuse(login)
            return OdooLoginRefused(_LOGIN_REFUSED)
        # Compared before anything is hidden: a database called "sale" would
        # turn the model into "[hidden].order".
        reason = stated_reason(text)
        if fault.faultCode == 403:
            denied = target is not None and _is_method_denied(reason, *target)
            return (OdooMethodDenied if denied else OdooAccessDenied)(message)
        missing = target is not None and _is_method_missing(reason, target[1])
        # Says whose words follow: the rest of the bridge's refusals are its own.
        return (OdooMethodMissing if missing else OdooRefused)(
            f"Odoo error: {message}" if message else None
        )

    # ---- HTTP ----------------------------------------------------------------

    def _check_status(self, answer: _Answer, *, write: bool) -> None:
        """Return for a 200; otherwise raise what the status means."""
        status = answer.status
        if status == 200:
            return
        if 300 <= status < 400:
            secure = answer.location.lower().startswith("https://")
            plain = urlsplit(self._config.url).scheme.lower() == "http"
            raise OdooUnreachable(_USE_HTTPS if secure and plain else _REDIRECTED)
        if status == 429:
            wait = answer.retry_after
            raise OdooRateLimited(float(wait) if re.fullmatch(r"[0-9]{1,6}", wait) else None)
        if write and (status < 400 or status >= 500 or status == 408):
            # A gateway that gave up waiting says nothing about Odoo.
            raise WriteOutcomeUnknown()
        if status == 404:
            raise OdooUnreachable(_MODULE_MISSING)
        if status == 413:
            raise OdooRefused("The request is too large for Odoo. Send less data at once.")
        if status in (401, 403):
            raise OdooUnreachable(
                f"The request was refused before it reached Odoo's MCP module (HTTP {status}). "
                "Check the firewall or proxy in front of Odoo."
            )
        raise OdooUnreachable(f"Odoo answered with an error (HTTP {status}).")

    @asynccontextmanager
    async def _slot(
        self, login: _Login | None = None, start_by: float | None = None
    ) -> AsyncIterator[None]:
        """Held for one request until its answer is evaluated, so a refused
        `login` is known before the next one starts and is not sent again."""
        try:
            async with asyncio.timeout(None if start_by is None else start_by - _now()):
                await self._slots.acquire()
        except TimeoutError:
            raise OdooNotStarted from None
        try:
            # A free slot is taken without waiting, so also when time is up.
            if start_by is not None and _now() > start_by:
                raise OdooNotStarted
            if (
                login is not None
                and login is not self._login
                and self._login_refused_until > _now()
            ):
                raise OdooLoginRefused(self._login_refusal)
            yield
        finally:
            self._slots.release()

    async def _send(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        content: bytes | None = None,
        write: bool = False,
    ) -> _Answer:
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
        except _Unusable as exc:
            failure: OdooError = OdooUnreachable(str(exc))
            if write:
                failure = WriteOutcomeUnknown()
            elif isinstance(exc, _TooLarge):
                failure = OdooAnswerTooLarge(str(exc))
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
    ) -> _Answer:
        url = f"{self._config.url}{path}"
        async with http.stream(
            method, url, headers=headers, content=content, extensions={"trace": progress}
        ) as response:
            body = await _read_capped(response)
            return _Answer(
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
        raise _Unusable("Odoo answered in an unsupported encoding.")
    unzip = zlib.decompressobj(wbits=31) if encoding == "gzip" else None
    body = bytearray()
    received = False
    try:
        async for chunk in response.aiter_raw():
            received = True
            room = MAX_ANSWER_BYTES + 1 - len(body)
            body += unzip.decompress(chunk, room) if unzip else chunk
            if len(body) > MAX_ANSWER_BYTES:
                raise _TooLarge(_TOO_LARGE)
    except zlib.error:
        raise _Unusable("Odoo's answer is damaged.") from None
    if unzip and received and not unzip.eof:
        raise _Unusable("Odoo's answer is incomplete.")
    return bytes(body)


async def _json(answer: _Answer) -> Any:
    """The decoded body, None when it is not JSON."""
    try:
        return await asyncio.to_thread(json.loads, answer.body)
    except (ValueError, RecursionError):
        return None


def _encode(method: str, params: tuple[Any, ...]) -> bytes:
    problem = "The values cannot be sent to Odoo."
    try:
        plain = tuple(_sendable(value) for value in params)
        return xmlrpc.client.dumps(plain, method, encoding="utf-8", allow_none=True).encode()
    except _Unusable as exc:
        problem = str(exc)
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    raise OdooRefused(problem)


def _sendable(value: Any) -> Any:
    """What XML-RPC would drop or refuse, in the form Odoo reads it."""
    if isinstance(value, str):
        if _NOT_XML.search(value):
            raise _Unusable("A text contains control characters, which Odoo cannot store.")
        return value
    if isinstance(value, Mapping):
        return {_sendable(key): _sendable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_sendable(item) for item in value]
    if isinstance(value, dt.datetime):
        # XML-RPC has no time zone, and Odoo reads every time as UTC.
        return value.astimezone(dt.UTC).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, int) and not -(2**31) <= value < 2**31:
        # Amounts pass as a decimal number; that is exact up to 2**53.
        if abs(value) > 2**53:
            raise _Unusable("A number is too large for Odoo.")
        return float(value)
    return value


def _decode(body: bytes) -> Any:
    """Parse an XML-RPC answer. `<nil/>` becomes None, base64 bytes, and a
    date-time element a datetime (Odoo itself sends dates as text). Raises
    Fault for a refusal and `_Unusable` for anything malformed; XML with a
    DTD, the only place entities can be declared, is malformed here."""
    try:
        target = xmlrpc.client.Unmarshaller(use_builtin_types=True)
        parser = DefusedExpatParser(target, forbid_dtd=True)
        parser.feed(body)
        parser.close()
        (value,) = target.close()
    except xmlrpc.client.Fault:
        raise
    except Exception:
        # Whatever the parser trips over, the text may quote the answer.
        raise _Unusable("Odoo's answer is not readable.") from None
    return value


def _check_model_name(model: str) -> None:
    """Also keeps an invented name from becoming a different URL path."""
    if not _MODEL_NAME.fullmatch(model):
        raise OdooRefused("This is not a valid Odoo model name, e.g. 'res.partner'.")


def _not_enabled(model: str) -> OdooAccessDenied:
    return OdooAccessDenied(f"Access denied: Model '{model}' is not enabled for MCP access.")


def _is_method_missing(reason: str, method: str) -> bool:
    """How Odoo says so, up to 17 and from 18 on. The whole text has to match:
    a refusal may quote what the caller sent."""
    return bool(
        re.fullmatch(
            rf"(?:(?:type object )?'[\w.]+'(?: object)? has no attribute '{method}'"
            rf"|The method '[\w.]+\.{method}' does not exist)\.?",
            reason,
        )
    )


def _is_method_denied(reason: str, model: str, method: str) -> bool:
    denied = f"Access denied by MCP for model '{model}' method '{method}'"
    return reason.removesuffix(".") == denied


def _is_id(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
