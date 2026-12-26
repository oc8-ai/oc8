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
#: How much of a refusal is looked at. The patterns run on the event loop, so
#: their input is bounded and each of them takes linear time.
_MAX_INPUT_CHARS = 8000
_HIDDEN = "[hidden]"

_MODULE_PREFIX = re.compile(r"^\s*Internal Server Error in \w+:\s*")
_TRACEBACK = "Traceback (most recent call last)"
#: The line a traceback ends with: `odoo.exceptions.UserError: text`.
_RAISED = re.compile(r"^(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*(?::[ \t]*|$)", re.MULTILINE)
#: "Sorry, Jane Doe (id=7) doesn't have 'write' access to:"
_SORRY = re.compile(r"\bSorry, [^\n]{1,200}? \(id=\d+\)")
#: "(Record: res.partner(5,), User: 7)"
_USER_ID = re.compile(r"\b(?:user|uid|user id)\s*[:=]\s*\d+\b", re.IGNORECASE)


class OdooError(RuntimeError):
    """Base of every failure the bridge reports."""

    default_message = "The request to Odoo failed."
    #: Whether it is an answer: asked again, Odoo would say the same.
    refused = False

    def __init__(self, message: str | None = None, *, unclear: bool = False) -> None:
        """`unclear`: something broke or took too long in Odoo, which is no answer."""
        super().__init__(message or self.default_message)
        if unclear:
            self.refused = False


class OdooNotConfigured(OdooError):
    """The connection's settings are incomplete or unusable."""

    refused = True
    default_message = "The Odoo connection is not set up completely."


class OdooRefused(OdooError):
    """The request cannot be done as asked. Nothing was changed; the message
    says why, so the agent can correct itself."""

    default_message = "Odoo refused the request without saying why."
    refused = True


class OdooRecordMissing(OdooRefused):
    """There is no such record, or this login cannot see it."""


class OdooAccessDenied(OdooRefused):
    """The login, the model or the operation is not allowed."""

    default_message = "Access denied by Odoo."


class OdooLoginRefused(OdooAccessDenied):
    """Odoo does not take the login itself, so no other request will work."""

    default_message = "Odoo refused the login."


class OdooMethodMissing(OdooRefused):
    """This Odoo has no such method on the model."""


class OdooMethodDenied(OdooAccessDenied):
    """The module does not let the method through. It says the same about a
    method it does not know, so the method may just as well not exist."""


class OdooAnswerTooLarge(OdooRefused):
    """A read asked for more than the bridge takes in at once."""


class OdooUnreachable(OdooError):
    """No usable answer. For a write: it was provably not carried out."""

    default_message = "Odoo is not reachable."


class AddressRefused(OdooUnreachable):
    """The address leads somewhere a direct connection must not go. No
    connection was made. Not an `OdooRefused`: another record or model will not
    help."""

    default_message = (
        "oc8 does not connect to this Odoo: the address in the Odoo login leads to a private or "
        "reserved network address. If this Odoo runs in your own network, the operator of oc8 can "
        "allow it with OC8_OUTBOUND_ALLOWED_PRIVATE."
    )


class OdooNotStarted(OdooUnreachable):
    """A write was held back, because it could no longer end in time."""

    default_message = (
        "Nothing was changed: Odoo was too slow or too busy before the change could be sent, so "
        "it was not started. Try again later, or with fewer records at once."
    )


class OdooRateLimited(OdooError):
    """Odoo, or a proxy in front of it, asks for fewer requests. The words
    "rate limit" are what oc8 recognises to send fewer calls at once."""

    def __init__(self, retry_after: float | None = None) -> None:
        wait = f" Retry after {retry_after:g} s." if retry_after is not None else ""
        super().__init__(
            f"Odoo's rate limit is reached (HTTP 429); this request was not carried out.{wait}"
        )
        self.retry_after = retry_after


class WriteOutcomeUnknown(OdooError):
    """A write left the bridge and no clear answer came back."""

    default_message = (
        "Odoo did not confirm this change, so it may or may not have been carried out. "
        "Do not repeat it: first read the records in Odoo to see whether it is there."
    )


def stated_reason(text: str) -> str:
    """What Odoo itself says, nothing hidden yet: only to be compared with."""
    return _without_traceback(_MODULE_PREFIX.sub("", text)).strip()


def readable(text: str, config: BridgeConfig, uid: int | None = None) -> str:
    """Odoo's reason for a refusal, without the parts that are nobody's
    business: tracebacks, the user's id, the address, database and login."""
    text = stated_reason(text)
    cut = len(text) > _MAX_INPUT_CHARS
    text = text[:_MAX_INPUT_CHARS]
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
    if cut:
        # The cut may have left the first part of one of these at the end.
        hidden = (config.api_key, config.password, config.login, config.database, config.url)
        text = text[: -max(map(len, hidden))]
    text = _drop(_USER_ID, _SORRY.sub("Sorry, this login", text))
    if uid is not None:
        text = _drop(re.compile(rf"\((?:id|uid)\s*[=:]\s*{uid}\)"), text)
        text = re.sub(rf"\bres\.users\({uid},?\)", "res.users", text)
    text = text.strip()
    if len(text) > _MAX_REFUSAL_CHARS:
        text = text[:_MAX_REFUSAL_CHARS].rstrip() + "…"
    return text


def _drop(pattern: re.Pattern[str], text: str) -> str:
    """Remove every match and the comma and blanks before it. A pattern that
    starts with `\\s*` would do the same in quadratic time."""
    parts = []
    end = 0
    for match in pattern.finditer(text):
        parts.append(text[end : match.start()].rstrip().removesuffix(","))
        end = match.end()
    parts.append(text[end:])
    return "".join(parts)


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
