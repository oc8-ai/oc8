"""Odoo through the customer's "MCP Server" module.

The module offers two things: REST answers under `/mcp/` (who am I, which
models are enabled, what may be done with one) and Odoo's `execute_kw` over
XML-RPC under `/mcp/xmlrpc/`. It checks its own allow-list on both.

How a request travels, and what a lost answer means, is `transport`'s part.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import xmlrpc.client
from dataclasses import dataclass
from typing import Any

from defusedxml.xmlrpc import DefusedExpatParser

from mcp_bridge.backend import OPERATIONS, Operation
from mcp_bridge.base_backend import (
    HEADER_SAFE,
    LOGIN_REFUSED,
    BaseBackend,
    check_model_name,
    is_id,
    is_method_missing,
    is_model_missing,
    sendable,
)
from mcp_bridge.config import BridgeConfig
from mcp_bridge.errors import (
    OdooAccessDenied,
    OdooError,
    OdooLoginRefused,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
    readable,
    stated_reason,
)
from mcp_bridge.transport import Answer, Unusable, json_of

ACCESS_SECONDS = 300.0

_VALIDATE = "/mcp/auth/validate"
_MODELS = "/mcp/models"
_COMMON = "/mcp/xmlrpc/common"
_OBJECT = "/mcp/xmlrpc/object"
_SESSION = "/web/session/authenticate"

_METHOD_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")
#: How Odoo 16 and later begin what is an answer: a missing right, field or record, or a
#: call that is wrong.
_KNOWN = re.compile(
    r"Invalid (?:field|operator|aggregate method|\"order\" specified)\b"
    r"|Access Denied by |Access denied by MCP for model "
    r"|(?:Due to security restrictions, y|Y)ou are not allowed to access "
    r"|You do not have enough rights to access |Sorry, |Uh-oh! Looks like you have stumbled "
    r"|The requested operation can ?not be completed due to security restrictions"
    r"|Record does not exist or has been deleted"
)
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

#: What Odoo's AI was given to read: a source can take its text from a file, a
#: document or an article, and its pieces do not say from which.
_AI_TEXTS = frozenset({"ai.agent.source", "ai.embedding"})

_now = time.monotonic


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


class ModuleBackend(BaseBackend[_Login]):
    """`Backend` over the "MCP Server" module. One per process."""

    guards_related = False
    not_found = _MODULE_MISSING
    behind = "Odoo's MCP module"

    def __init__(self, config: BridgeConfig) -> None:
        super().__init__(config, guard=None)
        self._password_only = False
        self._access: dict[str, _Access] = {}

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

    def models_note(self) -> str | None:
        return None  # chosen in Odoo

    async def user_id(self) -> int:
        return (await self._logged_in()).uid

    def record_url(self, model: str, record_id: int) -> str:
        return f"{self._config.url}/odoo/{model}/{record_id}"

    def download_url(self, path: str) -> str:
        return f"{self._config.url}/web/content/{path}?download=true"

    async def check_sendable(self, values: Any) -> None:
        await asyncio.to_thread(_encode, "execute_kw", (values,))

    async def models(self) -> list[dict[str, Any]]:
        """The enabled models, `{"model", "name"}` each. Not those that
        `check_access` refuses whatever the module says."""
        models = (await self._rest(_MODELS)).get("models")
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise OdooUnreachable("Odoo's list of models is not readable.")
        return [m for m in models if m.get("model") not in _AI_TEXTS]

    # ---- access --------------------------------------------------------------

    async def _access_to(self, model: str) -> _Access:
        check_model_name(model)
        if model in _AI_TEXTS:
            raise OdooAccessDenied(
                f"Access denied: '{model}' holds text taken from files and articles and does not "
                "tell reliably whose they are, so it is never opened. Read the file or article "
                "itself"
            )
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
            raise OdooAccessDenied(f"Access to model '{model}' could not be checked.", unclear=True)
        access = _Access(asked + ACCESS_SECONDS, data.get("enabled") is True, operations)
        self._access[model] = access
        return access

    # ---- login ---------------------------------------------------------------

    async def _new_login(self) -> _Login:
        login = None if self._password_only else await self._key_login()
        if login is None:
            login = await self._password_login()
            self._password_only = True
        return login

    async def _key_login(self) -> _Login | None:
        """None when the secret is not an API key."""
        key = self._config.api_key
        if not HEADER_SAFE.fullmatch(key):
            return None
        headers = {"X-API-Key": key}
        async with self._slot():
            answer = await self._transport.send("GET", _VALIDATE, headers=headers)
        if answer.status == 401:
            return None
        data = await self._rest_data(answer)
        uid = data.get("user_id")
        if data.get("valid") is not True or not is_id(uid):
            raise OdooLoginRefused(LOGIN_REFUSED)
        return _Login(uid, key, headers, is_session=False)

    async def _password_login(self) -> _Login:
        """The XML-RPC endpoint takes the password itself, the REST endpoints
        want the cookie of a web session."""
        config = self._config
        password = config.password or config.api_key
        if not config.login:
            raise OdooLoginRefused(LOGIN_REFUSED)
        uid = await self._xmlrpc(
            _COMMON, "authenticate", (config.database, config.login, password, {}), write=False
        )
        if not is_id(uid):
            raise OdooLoginRefused(LOGIN_REFUSED)
        params = {"db": config.database, "login": config.login, "password": password}
        async with self._slot():
            answer = await self._transport.send(
                "POST",
                _SESSION,
                headers={"Content-Type": "application/json"},
                content=json.dumps({"jsonrpc": "2.0", "method": "call", "params": params}).encode(),
            )
        self._check_status(answer, write=False)
        body = await json_of(answer)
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
            answer = await self._transport.send("GET", path, headers=login.headers)
            if answer.status != 401 or not login.is_session:
                return await self._rest_data(answer, login)
        if self._login is login:  # else someone has already renewed it
            self._login = None
        login = await self._logged_in()
        async with self._slot(login):
            answer = await self._transport.send("GET", path, headers=login.headers)
            return await self._rest_data(answer, login)

    async def _rest_data(self, answer: Answer, login: _Login | None = None) -> dict[str, Any]:
        """The `data` of a module answer; its errors carry a `code` like E403."""
        body = await json_of(answer) if answer.status not in range(300, 400) else None
        error = body.get("error") if isinstance(body, dict) else None
        if answer.status != 429 and isinstance(error, dict) and error.get("code"):
            if answer.status == 401:
                if login is not None and not login.is_session:
                    self._refuse(login)
                raise OdooLoginRefused(LOGIN_REFUSED)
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
            answer = await self._transport.send(
                "POST", path, headers={"Content-Type": "text/xml"}, content=content, write=write
            )
            self._check_status(answer, write=write)
            try:
                return await asyncio.to_thread(_decode, answer.body)
            except xmlrpc.client.Fault as fault:
                refusal = self._refusal(fault, write=write, login=login, target=target)
            except Unusable as exc:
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
            return OdooLoginRefused(LOGIN_REFUSED)
        # Compared before anything is hidden: a database called "sale" would
        # turn the model into "[hidden].order".
        reason = stated_reason(text)
        if fault.faultCode == 403:
            denied = target is not None and _is_method_denied(reason, *target)
            return (OdooMethodDenied if denied else OdooAccessDenied)(message)
        missing = target is not None and is_method_missing(reason, target[1])
        # Says whose words follow: the rest of the bridge's refusals are its own.
        return (OdooMethodMissing if missing else OdooRefused)(
            f"Odoo error: {message}" if message else None,
            unclear=not missing and not _is_known(reason, target[0] if target else ""),
        )


def _is_known(reason: str, model: str) -> bool:
    """Whether it is an answer. The module sends whatever was raised with the same code,
    a full pool or a lost database too, so only what Odoo is known to say counts. It
    says who may not read a record in the user's language, but with the model's name."""
    of = re.escape(model)
    return bool(
        _KNOWN.match(reason)
        or is_model_missing("KeyError", reason, model)
        or is_model_missing("", reason, model)
        or (model and re.search(rf"\({of}(?:: [\d, ]+)?\)|\b{of}\([\d, ]*\)", reason))
    )


def _encode(method: str, params: tuple[Any, ...]) -> bytes:
    problem = "The values cannot be sent to Odoo."
    try:
        plain = tuple(sendable(value) for value in params)
        return xmlrpc.client.dumps(plain, method, encoding="utf-8", allow_none=True).encode()
    except Unusable as exc:
        problem = str(exc)
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    raise OdooRefused(problem)


def _decode(body: bytes) -> Any:
    """Parse an XML-RPC answer. `<nil/>` becomes None, base64 bytes, and a
    date-time element a datetime (Odoo itself sends dates as text). Raises
    Fault for a refusal and `Unusable` for anything malformed; XML with a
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
        raise Unusable("Odoo's answer is not readable.") from None
    return value


def _not_enabled(model: str) -> OdooAccessDenied:
    return OdooAccessDenied(f"Access denied: Model '{model}' is not enabled for MCP access.")


def _is_method_denied(reason: str, model: str, method: str) -> bool:
    denied = f"Access denied by MCP for model '{model}' method '{method}'"
    return reason.removesuffix(".") == denied
