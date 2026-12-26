"""What both ways to reach Odoo do alike: the login, which is made once and
held back after a refusal, values that can be sent, and the plain HTTP errors.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, ClassVar, TypeGuard
from urllib.parse import urlsplit

from mcp_bridge.config import BridgeConfig
from mcp_bridge.errors import (
    OdooAccessDenied,
    OdooLoginRefused,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
)
from mcp_bridge.outbound import Guard
from mcp_bridge.transport import Answer, Transport, Unusable

#: Odoo locks a login after a few wrong attempts, so a refused one is not
#: tried again right away.
REFUSED_LOGIN_SECONDS = 60.0

#: What a request header can carry, blanks excluded.
HEADER_SAFE = re.compile(r"[\x21-\x7e]+")
MODEL_NAME = re.compile(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*")
#: Characters XML 1.0 cannot carry, not even escaped.
_NOT_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")

LOGIN_REFUSED = "Odoo refused the login. Check the user name and the API key or password in oc8."
_USE_HTTPS = (
    "Odoo only answers over https. Change the address of the Odoo login in oc8 so that it "
    "starts with https://."
)
_REDIRECTED = (
    "Odoo redirects to another address, which is not followed. Enter the address Odoo "
    "really runs at in the Odoo login in oc8."
)

_now = time.monotonic


@dataclass(slots=True)
class _Shared:
    task: asyncio.Task[Any]
    waiting: int = 0


class BaseBackend[LoginT](ABC):
    """`LoginT` is what a login gives: whatever later requests need of it."""

    #: Said for a 404, and what a 401 or 403 did not let the request reach.
    not_found: ClassVar[str]
    behind: ClassVar[str]

    def __init__(self, config: BridgeConfig, *, guard: Guard | None) -> None:
        self._config = config
        self._transport = Transport(config, guard=guard)
        self._login: LoginT | None = None
        self._login_refused_until = 0.0
        self._login_refusal = ""
        self._shared: dict[str, _Shared] = {}

    async def aclose(self) -> None:
        for shared in list(self._shared.values()):
            shared.task.cancel()
        await self._transport.aclose()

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

    @abstractmethod
    async def _new_login(self) -> LoginT:
        """Log in. `OdooAccessDenied` means that Odoo said no."""

    async def _logged_in(self) -> LoginT:
        if self._login is not None:
            return self._login
        login: LoginT = await self._once("login", self._log_in)
        return login

    async def _log_in(self) -> LoginT:
        if self._login_refused_until > _now():
            raise OdooLoginRefused(self._login_refusal)
        try:
            login = await self._new_login()
        except OdooAccessDenied as exc:
            self._login_refused_until = _now() + REFUSED_LOGIN_SECONDS
            self._login_refusal = str(exc)
            raise OdooLoginRefused(str(exc)) from None
        self._login = login
        return login

    def _refuse(self, login: LoginT) -> None:
        """Odoo no longer takes this login: a revoked key, a changed password.
        Forget it and hold back, unless someone has already logged in anew."""
        if self._login is login:
            self._login = None
            self._login_refused_until = _now() + REFUSED_LOGIN_SECONDS
            self._login_refusal = LOGIN_REFUSED

    # ---- HTTP ----------------------------------------------------------------

    def _check_status(self, answer: Answer, *, write: bool) -> None:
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
            raise OdooUnreachable(self.not_found)
        if status == 413:
            raise OdooRefused("The request is too large for Odoo. Send less data at once.")
        if status in (401, 403):
            raise OdooUnreachable(
                f"The request was refused before it reached {self.behind} (HTTP {status}). "
                "Check the firewall or proxy in front of Odoo."
            )
        raise OdooUnreachable(f"Odoo answered with an error (HTTP {status}).")

    @asynccontextmanager
    async def _slot(
        self, login: LoginT | None = None, start_by: float | None = None
    ) -> AsyncIterator[None]:
        """Held for one request until its answer is evaluated, so a refused
        `login` is known before the next one starts and is not sent again."""
        async with self._transport.slot(start_by):
            if (
                login is not None
                and login is not self._login
                and self._login_refused_until > _now()
            ):
                raise OdooLoginRefused(self._login_refusal)
            yield


def sendable(value: Any, *, wide: bool = False) -> Any:
    """Values in the form Odoo reads them; `Unusable` for what it could not
    store. `wide` for a protocol that has whole numbers over 32 bits."""
    if isinstance(value, str):
        if _NOT_XML.search(value):
            raise Unusable("A text contains control characters, which Odoo cannot store.")
        return value
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise Unusable("The values cannot be sent to Odoo.")
        return {sendable(k): sendable(item, wide=wide) for k, item in value.items()}
    if isinstance(value, list | tuple):
        return [sendable(item, wide=wide) for item in value]
    if isinstance(value, dt.datetime):
        # Neither protocol has time zones, and Odoo reads every time as UTC.
        return value.astimezone(dt.UTC).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, int) and not -(2**31) <= value < 2**31:
        # Amounts pass as a decimal number; that is exact up to 2**53.
        if abs(value) > 2**53:
            raise Unusable("A number is too large for Odoo.")
        return value if wide else float(value)
    return value


def check_model_name(model: str) -> None:
    """Also keeps an invented name from becoming a different URL path."""
    if not MODEL_NAME.fullmatch(model):
        raise OdooRefused("This is not a valid Odoo model name, e.g. 'res.partner'.")


def is_method_missing(reason: str, method: str) -> bool:
    """How Odoo says so, up to 17 and from 18 on. The whole text has to match:
    a refusal may quote what the caller sent."""
    return bool(
        re.fullmatch(
            rf"(?:(?:type object )?'[\w.]+'(?: object)? has no attribute '{method}'"
            rf"|The method '[\w.]+\.{method}' does not exist)\.?",
            reason,
        )
    )


def is_model_missing(kind: str, reason: str, model: str) -> bool:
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


def is_id(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0
