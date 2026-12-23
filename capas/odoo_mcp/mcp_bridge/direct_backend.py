"""Odoo through its own interface, without an add-on.

From Odoo 19 on, an API key works on JSON-2, `/json/2/<model>/<method>` with
named arguments. Before 19, and for a password on any version, there is
`/jsonrpc` with Odoo's `execute_kw`. The login finds out which one it is and
every request of that login uses it; nothing is sent on one and then again on
the other.

Nobody on the other side knows what this connection is meant for. So the
models chosen in oc8 are checked here, only the methods in `_METHODS` exist,
and the address is checked for every new connection.

When a write failed, the name of the error decides whether that is certain:

* JSON-2 answers with a status. With a 5xx, only Odoo's own exceptions and
  Python's are taken as raised by the method, which is then undone. Any other
  name, or none, leaves it open. That includes the database's errors about
  concurrent changes: they are undone as well, but this list stays short.
* `/jsonrpc` answers 200 and reports an error after undoing everything, also a
  concurrent change it gave up on. Two kinds leave it open: the connection to
  the database broke, perhaps while it confirmed; and the result could not be
  put into JSON, which `/jsonrpc` does only after the change is stored.

What a database driver says is never passed on: it names servers and users. A
read that failed because the database is gone is an outage and no refusal. Of
all other errors, only those in `_QUOTED` are passed on in their own words; any
other can name a server Odoo talks to, such as its mail server.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from mcp_bridge.backend import OPERATIONS, Operation
from mcp_bridge.base_backend import (
    HEADER_SAFE,
    LOGIN_REFUSED,
    BaseBackend,
    check_model_name,
    is_id,
    is_method_missing,
    sendable,
)
from mcp_bridge.config import BridgeConfig
from mcp_bridge.errors import (
    OdooAccessDenied,
    OdooError,
    OdooLoginRefused,
    OdooMethodMissing,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
    readable,
    stated_reason,
)
from mcp_bridge.outbound import Guard
from mcp_bridge.transport import Answer, Unusable, json_of

Level = Literal["read", "write", "delete"]

_ALLOWED: Mapping[Level, frozenset[Operation]] = {
    "read": frozenset({"read"}),
    "write": frozenset({"read", "write", "create"}),
    "delete": frozenset(OPERATIONS),
}


class Policy(Protocol):
    """What was chosen in the Odoo login in oc8."""

    def level(self, model: str) -> Level | None:
        """The most that may be done with it; None for a closed model."""

    def models(self) -> list[str]:
        """The open models, whether this Odoo has them or not."""

    def reason(self, model: str) -> str:
        """Why a closed model is closed, for the agent to read."""


#: The only methods that are sent: what each needs, and the names JSON-2 has
#: for the arguments the tools give by position.
_METHODS: Mapping[str, tuple[Operation, tuple[str, ...]]] = {
    "fields_get": ("read", ()),
    "search": ("read", ("domain",)),
    "search_count": ("read", ("domain",)),
    "formatted_read_group": ("read", ("domain",)),
    "read_group": ("read", ("domain",)),
    "read": ("read", ("ids", "fields")),
    "create": ("create", ("vals_list",)),
    "write": ("write", ("ids", "vals")),
    "unlink": ("unlink", ("ids",)),
    "message_post": ("write", ("ids",)),
}

_JSONRPC = "/jsonrpc"
_VERSION = "/web/webclient/version_info"
_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

_NOT_FOUND = (
    "No Odoo answers at this address. Check the address and the database name of the Odoo login "
    "in oc8."
)
_NOT_READABLE = "Odoo's answer is not readable."
_LOGIN_FAILED = (
    "Odoo could not check the login. Check the database name of the Odoo login in oc8, and "
    "whether Odoo itself works."
)
_OTHER_USER = (
    "The API key belongs to another user than the user name in the Odoo login in oc8, so it is "
    "not used. Enter the user name the key was made for."
)
_USER_UNKNOWN = (
    "oc8 could not check which user the API key belongs to, so it is not used. In Odoo, the user "
    "needs the right to read their own user record."
)
_USER_MISSING = "The user name is missing. Enter it in the Odoo login in oc8."
_JSONRPC_NEEDED = (
    "This Odoo does not answer at /jsonrpc, which is the only way to reach a version before 19 "
    "directly. Check the firewall or proxy in front of Odoo."
)
_DATABASE_DOWN = (
    "Odoo could not use its database, so there is no answer. Check whether Odoo itself works."
)
_DATABASE_REFUSED = (
    "Odoo's database did not accept the request, and nothing was changed. A number may be too "
    "large, the request may take too long, or somebody changed the same records at that moment."
)
_FAILED_INSIDE = (
    "Something failed inside Odoo, and nothing was changed. Odoo's own log says what it was."
)
_KEY_NEEDED = "This Odoo does not take a password here. Enter an API key in the Odoo login in oc8."

#: Raised by the method itself, or by Odoo about it.
_FROM_THE_METHOD = ("odoo.exceptions.", "builtins.")
#: The errors whose words are passed on: they are about what was asked for.
#: `NotFound` is what JSON-2 says about a missing model or method.
_QUOTED = re.compile(
    r"odoo\.exceptions\.\w+|builtins\.(?:ValueError|TypeError|KeyError)"
    r"|werkzeug\.exceptions\.NotFound"
)
#: Odoo's database driver, the first part of an error's name.
_DRIVERS = frozenset({"psycopg2", "psycopg"})
_OTHER_DRIVERS = frozenset(
    {"psycopg_pool", "asyncpg", "pg8000", "sqlalchemy", "sqlite3", "MySQLdb", "pymysql", "pyodbc"}
)
#: Errors of `_DRIVERS` for a database that is gone or takes no connection. It
#: may have gone while it confirmed a change. Those of other drivers all count.
_DATABASE_LOST = frozenset(
    {
        "Error",
        "DatabaseError",
        "InterfaceError",
        "OperationalError",
        "PoolError",
        "AdminShutdown",
        "CannotConnectNow",
        "ConnectionDoesNotExist",
        "ConnectionException",
        "ConnectionFailure",
        "CrashShutdown",
        "DatabaseDropped",
        "IdleInTransactionSessionTimeout",
        "IdleSessionTimeout",
        "SqlclientUnableToEstablishSqlconnection",
        "SqlserverRejectedEstablishmentOfSqlconnection",
        "TooManyConnections",
    }
)
#: Python's JSON encoder on the result: the method itself is done by then.
_ANSWER_NOT_SENDABLE = re.compile(
    r"is not JSON serializable|keys must be str, int|Circular reference detected"
    r"|maximum recursion depth exceeded|surrogates not allowed"
)


class _NotServed(OdooUnreachable):
    """This Odoo has no such address."""

    default_message = _NOT_FOUND


class _DatabaseDown(OdooUnreachable):
    """Odoo answers, but its database does not."""

    default_message = _DATABASE_DOWN


@dataclass(frozen=True, slots=True, repr=False)
class _Login:
    uid: int
    secret: str
    json2: bool


@dataclass(frozen=True, slots=True)
class _Raised:
    """An exception in Odoo. Its `debug` text is not even taken over."""

    name: str
    message: str = field(repr=False)


class DirectBackend(BaseBackend[_Login]):
    """`Backend` over Odoo's own interface. One per process."""

    not_found = _NOT_FOUND
    behind = "Odoo"

    def __init__(self, config: BridgeConfig, policy: Policy) -> None:
        super().__init__(config, guard=Guard(config.allowed_private))
        self._policy = policy
        self._password_only = False
        self._major = 0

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
        check_model_name(model)
        if method not in _METHODS:
            raise OdooRefused("The Odoo bridge does not use this method.")
        self._check(model, _METHODS[method][0])
        return await self._execute(model, method, args, kwargs, write=write, start_by=start_by)

    async def check_access(self, model: str, operation: Operation) -> None:
        check_model_name(model)
        self._check(model, operation)

    async def operations(self, model: str) -> dict[Operation, bool]:
        check_model_name(model)
        level = self._policy.level(model)
        return {o: level is not None and o in _ALLOWED[level] for o in OPERATIONS}

    async def user_id(self) -> int:
        return (await self._logged_in()).uid

    def record_url(self, model: str, record_id: int) -> str:
        """The old form while the version is unknown: newer ones take it too."""
        if self._major >= 18:
            return f"{self._config.url}/odoo/{model}/{record_id}"
        return f"{self._config.url}/web#id={record_id}&model={model}&view_type=form"

    def download_url(self, path: str) -> str:
        return f"{self._config.url}/web/content/{path}?download=true"

    async def check_sendable(self, values: Any) -> None:
        await asyncio.to_thread(_plain, values)

    async def models(self) -> list[dict[str, Any]]:
        """The open models this Odoo has, `{"model", "name"}` each. An ordinary
        user may not read Odoo's list of models; then all open ones, with the
        technical name for a name."""
        chosen = self._policy.models()
        if not chosen:
            return []
        try:
            domain = [["model", "in", chosen]]
            ids = await self._execute("ir.model", "search", [domain], {}, write=False)
            query = [ids, ["model", "name"]]
            rows = await self._execute("ir.model", "read", query, {}, write=False) if ids else []
        except OdooLoginRefused:
            raise
        except OdooAccessDenied:
            return [{"model": model, "name": model} for model in chosen]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise OdooUnreachable("Odoo's list of models is not readable.")
        names = {row.get("model"): row.get("name") for row in rows}
        return [{"model": m, "name": names[m] or m} for m in chosen if m in names]

    # ---- access --------------------------------------------------------------

    def _check(self, model: str, operation: Operation) -> None:
        level = self._policy.level(model)
        if level is None:
            raise OdooAccessDenied(self._policy.reason(model))
        if operation not in _ALLOWED[level]:
            raise OdooAccessDenied(
                f"Access denied: Operation '{operation}' not allowed on model '{model}'"
            )

    # ---- login ---------------------------------------------------------------

    async def _new_login(self) -> _Login:
        try:
            return await self._find_login()
        except OdooAccessDenied:
            raise
        except (OdooRefused, _DatabaseDown):
            # A wrong database name, mostly.
            failure = OdooUnreachable(_LOGIN_FAILED)
        raise failure

    async def _find_login(self) -> _Login:
        config = self._config
        if not config.login:
            raise OdooLoginRefused(_USER_MISSING)
        has_jsonrpc = await self._find_version()
        if self._major >= 19 and not self._password_only:
            uid = await self._uid_of_key()
            if uid is not None:
                # JSON-2 acts as whoever the key belongs to.
                if has_jsonrpc:
                    is_user = await self._authenticate(config.api_key) == uid
                else:
                    is_user = await self._login_name(uid) == config.login.strip()
                if not is_user:
                    raise OdooLoginRefused(_OTHER_USER)
                return _Login(uid, config.api_key, json2=True)
        if not has_jsonrpc:
            if self._major < 19:
                raise OdooUnreachable(_JSONRPC_NEEDED)
            raise OdooLoginRefused(_KEY_NEEDED)
        # An API key is taken in place of the password.
        secret = config.password or config.api_key
        uid = await self._authenticate(secret)
        stripped = secret.strip()
        if uid is None and stripped and stripped != secret:
            # Pasted with a blank or a line break. Tried once: Odoo locks a
            # login after a few wrong attempts.
            secret = stripped
            uid = await self._authenticate(secret)
        if uid is None:
            raise OdooLoginRefused(LOGIN_REFUSED)
        self._password_only = True
        return _Login(uid, secret, json2=False)

    async def _find_version(self) -> bool:
        """Learn Odoo's version; the result is whether it has `/jsonrpc`."""
        has_jsonrpc = True
        try:
            info = await self._jsonrpc(_JSONRPC, _service("common", "version"))
        except _NotServed:
            has_jsonrpc = False
            info = await self._jsonrpc(_VERSION, {})
        self._major = _major(info)
        return has_jsonrpc

    async def _uid_of_key(self) -> int | None:
        """None when JSON-2 does not take the secret: it is a password, or
        JSON-2 is not served."""
        key = self._config.api_key
        if not HEADER_SAFE.fullmatch(key):
            return None
        async with self._slot():
            answer = await self._send_json2("res.users", "context_get", b"{}", key)
            if answer.status in (401, 404):
                return None
            context = await self._json2_result(answer)
        uid = context.get("uid") if isinstance(context, dict) else None
        if not is_id(uid):
            raise OdooUnreachable(_LOGIN_FAILED)
        return uid

    async def _login_name(self, uid: int) -> str:
        """The user name of the key's owner, over JSON-2. Not a tool's request,
        so the policy has no say in it."""
        content = _encode({"ids": [uid], "fields": ["login"]})
        rows = None
        try:
            async with self._slot():
                answer = await self._send_json2("res.users", "read", content, self._config.api_key)
                rows = await self._json2_result(answer)
        except OdooLoginRefused:
            raise
        except OdooRefused:
            pass
        row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
        name = row.get("login") if isinstance(row, dict) and row.get("id") == uid else None
        if not isinstance(name, str) or not name.strip():
            raise OdooLoginRefused(_USER_UNKNOWN)
        return name.strip()

    async def _authenticate(self, secret: str) -> int | None:
        """None when Odoo does not take the secret for the stored user."""
        config = self._config
        params = _service("common", "authenticate", config.database, config.login, secret, {})
        try:
            uid = await self._jsonrpc(_JSONRPC, params)
        except OdooLoginRefused:
            return None
        return uid if is_id(uid) else None

    # ---- requests ------------------------------------------------------------

    async def _execute(
        self,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        write: bool,
        start_by: float | None = None,
    ) -> Any:
        """`call` without asking whether the model is open."""
        # Checked before the login: what cannot be sent costs no request.
        args, kwargs = await asyncio.to_thread(_plain, [args, kwargs])
        named = _named(method, args, kwargs)
        login = await self._logged_in()
        target = (model, method)
        if login.json2:
            content = await asyncio.to_thread(_encode, named)
            async with self._slot(login, start_by):
                answer = await self._send_json2(model, method, content, login.secret, write=write)
                return await self._json2_result(answer, write=write, login=login, target=target)
        params = _service(
            "object",
            "execute_kw",
            *(self._config.database, login.uid, login.secret, model, method, args, kwargs),
        )
        return await self._jsonrpc(
            _JSONRPC, params, write=write, login=login, target=target, start_by=start_by
        )

    async def _send_json2(
        self, model: str, method: str, content: bytes, key: str, *, write: bool = False
    ) -> Answer:
        headers = {**_HEADERS, "Authorization": f"bearer {key}"}
        path = f"/json/2/{model}/{method}"
        return await self._transport.send(
            "POST", path, headers=headers, content=content, write=write
        )

    async def _json2_result(
        self,
        answer: Answer,
        *,
        write: bool = False,
        login: _Login | None = None,
        target: tuple[str, str] | None = None,
    ) -> Any:
        body = await json_of(answer)
        status = answer.status
        if status == 200 and (body is not None or answer.body.strip() == b"null"):
            return body
        if status == 401:
            if login is not None:
                self._refuse(login)
            raise OdooLoginRefused(LOGIN_REFUSED)
        raised = _raised(body)
        if raised is None and isinstance(body, dict) and status == 500 and not write:
            raise OdooUnreachable(_FAILED_INSIDE)
        if raised is None or status < 400 or status in (408, 429):
            self._check_status(answer, write=write)
            raise WriteOutcomeUnknown if write else OdooUnreachable(_NOT_READABLE)
        if write and status >= 500 and not raised.name.startswith(_FROM_THE_METHOD):
            raise WriteOutcomeUnknown
        raise self._refusal(raised, write=write, login=login, target=target, status=status)

    async def _jsonrpc(
        self,
        path: str,
        params: dict[str, Any],
        *,
        write: bool = False,
        login: _Login | None = None,
        target: tuple[str, str] | None = None,
        start_by: float | None = None,
    ) -> Any:
        payload = {"jsonrpc": "2.0", "method": "call", "params": params}
        content = await asyncio.to_thread(_encode, payload)
        async with self._slot(login, start_by):
            answer = await self._transport.send(
                "POST", path, headers=_HEADERS, content=content, write=write
            )
            if answer.status == 404:
                raise _NotServed
            self._check_status(answer, write=write)
            body = await json_of(answer)
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(body, dict) and error is None and ("result" in body or "jsonrpc" in body):
                return body.get("result")  # left out when the method returned none
            raised = _raised(error.get("data")) if isinstance(error, dict) else None
            if raised is None:
                unclear = _NOT_READABLE if error is None else _FAILED_INSIDE
                raise WriteOutcomeUnknown if write else OdooUnreachable(unclear)
            raise self._refusal(raised, write=write, login=login, target=target)

    def _refusal(
        self,
        raised: _Raised,
        *,
        write: bool,
        login: _Login | None,
        target: tuple[str, str] | None,
        status: int = 200,
    ) -> OdooError:
        kind = raised.name.rpartition(".")[2]
        source = raised.name.partition(".")[0]
        if source in _OTHER_DRIVERS or (source in _DRIVERS and kind in _DATABASE_LOST):
            return WriteOutcomeUnknown() if write else _DatabaseDown()
        if source in _DRIVERS:
            return OdooRefused(_DATABASE_REFUSED)
        if kind == "AccessDenied":  # unlike AccessError, this is about the login
            if login is not None:
                self._refuse(login)
            return OdooLoginRefused(LOGIN_REFUSED)
        if write and _ANSWER_NOT_SENDABLE.search(raised.message):
            return WriteOutcomeUnknown()
        message = _FAILED_INSIDE
        if _QUOTED.fullmatch(raised.name):
            uid = login.uid if login is not None else None
            message = readable(raised.message, self._config, uid)
        if kind == "AccessError" or status == 403:
            return OdooAccessDenied(message)
        # Compared before anything is hidden: a database called "sale" would
        # turn the model into "[hidden].order".
        reason = stated_reason(raised.message).removeprefix("404 Not Found: ")
        reason = re.sub(r"^the method ", "The method ", reason)
        if target is not None and _is_model_missing(kind, reason, target[0]):
            return OdooRefused(f"Model '{target[0]}' not found in Odoo instance.")
        missing = target is not None and is_method_missing(reason, target[1])
        # Says whose words follow: the rest of the bridge's refusals are its own.
        return (OdooMethodMissing if missing else OdooRefused)(
            f"Odoo error: {message}" if message else None
        )


def _service(service: str, method: str, *args: Any) -> dict[str, Any]:
    return {"service": service, "method": method, "args": list(args)}


def _named(method: str, args: list[Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    names = _METHODS[method][1]
    given = dict(zip(names, args, strict=False))
    if len(args) > len(names) or given.keys() & kwargs.keys():
        raise OdooRefused("The Odoo bridge does not use this method with these arguments.")
    # The tools give one record bare in some places; the names mean lists.
    for name in given.keys() & {"ids", "vals_list"}:
        if not isinstance(given[name], list):
            given[name] = [given[name]]
    return given | kwargs


_NOT_SENDABLE = "The values cannot be sent to Odoo."


def _plain(values: Any) -> Any:
    """The values as JSON has them; `OdooRefused` for what cannot be sent."""
    problem = _NOT_SENDABLE
    try:
        return _json_value(sendable(values, wide=True))
    except Unusable as exc:
        problem = str(exc)
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    raise OdooRefused(problem)


def _json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError
    if value is None or isinstance(value, str | int | float):
        return value
    raise TypeError


def _encode(payload: Any) -> bytes:
    try:
        return json.dumps(payload).encode()
    except (TypeError, ValueError, RecursionError):
        pass  # nested too deeply for the encoder
    raise OdooRefused(_NOT_SENDABLE)


def _raised(body: Any) -> _Raised | None:
    """The exception an error answer tells of; None when it names none."""
    name = body.get("name") if isinstance(body, dict) else None
    if not isinstance(name, str) or not name:
        return None
    message = body.get("message")
    return _Raised(name, message if isinstance(message, str) else "")


def _major(info: Any) -> int:
    """19 from `[19, 0, 0, "final", 0, ""]`; Odoo Online has "saas~18" there."""
    version = info.get("server_version_info") if isinstance(info, dict) else None
    first = str(version[0]) if isinstance(version, list) and version else ""
    found = re.fullmatch(r"(?:saas~)?([0-9]{1,4})", first)
    if found is None:
        raise OdooUnreachable(_NOT_FOUND)
    return int(found[1])


def _is_model_missing(kind: str, reason: str, model: str) -> bool:
    """The whole text has to match, as for a missing method."""
    if kind == "KeyError":
        return reason.strip("'\"") == model
    name = re.escape(model)
    return bool(
        re.fullmatch(
            rf"(?:the model|object) ['\"]?{name}['\"]? (?:doesn't|does not) exist\.?",
            reason,
            re.IGNORECASE,
        )
    )
