"""What can go wrong between the bridge and Odoo.

Every message is read by the agent and the operator. None names the address,
the database, the login or the key: the wording is fixed, and the one text
taken from Odoo (why it refused) goes through `readable` first.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from mcp_bridge.config import BridgeConfig

_MAX_REFUSAL_CHARS = 1000
_HIDDEN = "[hidden]"

_MODULE_PREFIX = re.compile(r"^\s*Internal Server Error in \w+:\s*")
_TRACEBACK = "Traceback (most recent call last)"
#: The line a traceback ends with: `odoo.exceptions.UserError: text`.
_RAISED = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?::[ \t]*|$)", re.MULTILINE)
#: "Sorry, Jane Doe (id=7) doesn't have 'write' access to:"
_SORRY = re.compile(r"\bSorry, [^\n]{1,200}? \(id=\d+\)")
#: "(Record: res.partner(5,), User: 7)"
_USER_ID = re.compile(r",?\s*\b(?:user|uid|user id)\s*[:=]\s*\d+\b", re.IGNORECASE)


class OdooError(RuntimeError):
    """Base of every failure the bridge reports."""

    default_message = "The request to Odoo failed."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.default_message)


class OdooNotConfigured(OdooError):
    """The connection's settings are incomplete or unusable."""

    default_message = "The Odoo connection is not set up completely."


class OdooRefused(OdooError):
    """The request cannot be done as asked. Nothing was changed; the message
    says why, so the agent can correct itself."""

    default_message = "Odoo refused the request without saying why."


class OdooAccessDenied(OdooRefused):
    """The login, the model or the operation is not allowed."""

    default_message = "Access denied by Odoo."


class OdooUnreachable(OdooError):
    """No usable answer. For a write: it was provably not carried out."""

    default_message = "Odoo is not reachable."


class OdooRateLimited(OdooError):
    """Odoo, or a proxy in front of it, asks for fewer requests. The words
    "rate limit" are what oc8 recognises to send fewer calls at once."""

    def __init__(self, retry_after: float | None = None) -> None:
        wait = f" Retry after {retry_after:g} s." if retry_after is not None else ""
        super().__init__(f"Odoo's rate limit is reached (HTTP 429); nothing was done.{wait}")
        self.retry_after = retry_after


class WriteOutcomeUnknown(OdooError):
    """A write left the bridge and no clear answer came back."""

    default_message = (
        "Odoo did not confirm this change, so it may or may not have been carried out. "
        "Do not repeat it: first read the records in Odoo to see whether it is there."
    )


def readable(text: str, config: BridgeConfig, uid: int | None = None) -> str:
    """Odoo's reason for a refusal, without the parts that are nobody's
    business: tracebacks, the user's id, the address, database and login."""
    text = _without_traceback(_MODULE_PREFIX.sub("", text))
    for secret in (config.api_key, config.password):
        if secret:
            text = text.replace(secret, _HIDDEN)
    parts = urlsplit(config.url)
    host = re.escape(parts.hostname or "")
    text = re.sub(
        rf"(?:https?://)?(?<![\w.-])\[?{host}\]?(?::\d+)?(?![\w-])(?:/[^\s'\"<>]*)?",
        _HIDDEN,
        text,
        flags=re.IGNORECASE,
    )
    if config.login:
        text = re.sub(rf"(?<!\w){re.escape(config.login)}(?!\w)", _HIDDEN, text, flags=re.I)
    text = re.sub(rf"(?<!\w){re.escape(config.database)}(?!\w)", _HIDDEN, text)
    text = _USER_ID.sub("", _SORRY.sub("Sorry, this login", text))
    if uid is not None:
        text = re.sub(rf"\s*\((?:id|uid)\s*[=:]\s*{uid}\)", "", text)
        text = re.sub(rf"\bres\.users\({uid},?\)", "res.users", text)
    text = text.strip()
    if len(text) > _MAX_REFUSAL_CHARS:
        text = text[:_MAX_REFUSAL_CHARS].rstrip() + "…"
    return text


def _without_traceback(text: str) -> str:
    before, found, trace = text.rpartition(_TRACEBACK)
    if not found:
        return text
    before = before.partition(_TRACEBACK)[0].strip()
    if before:
        return before
    # Frames are indented and start after the marker's own line.
    raised = _RAISED.search(trace, trace.find("\n") + 1) if "\n" in trace else None
    return trace[raised.end() :] if raised else ""
