"""The `whatsapp.message_received` event: Meta pushes every message a
customer writes to the business number to the Meta app's callback URL, which
is core's webhook for this capa
(`POST /api/v1/events/whatsapp/webhook/{organisation id}`,
`oc8.events.webhooks`), and core starts the agents that listen on the login
the call was signed for.

Runs in the core process. The bridge's `mcp_bridge/client.py` is loaded here
by its path under a name of its own (`_load_client`): importing it as
`mcp_bridge.client` would leave the generic name `mcp_bridge` cached in the
core process, where another capa's bridge package of the same name could be
handed ours (see `oc8.capas.loader`).

The call, in core's order:

* `route` reads the phone number id the call claims to be for (the first
  `entry[].changes[].value.metadata.phone_number_id`), so core verifies only
  the login with that `phone_number_id` (`routing_field`).
* `verify` checks Meta's `X-Hub-Signature-256`: HMAC-SHA256 of the raw body
  with the login's app secret, compared in constant time. Anything it cannot
  check fails closed.
* `parse` yields one event per customer message for the login's own number,
  with the customer's number as the conversation key: core logs it and builds
  the conversation's history for the run (`oc8.conversations.log`). Status
  updates of sent messages, a customer's reactions and system or unsupported
  notices start nothing.

Meta registers the callback only after its `GET` check (`hub.mode`,
`hub.verify_token`, `hub.challenge`) is answered: `handshake` agrees when the
token is the login's verify token, compared in constant time; core validates
and echoes the challenge.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import logging
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

from oc8.conversations.log import ConversationRef
from oc8.events.sources import PolledEvent

logger = logging.getLogger("oc8.plugin.whatsapp.events")

EVENT_TYPE = "whatsapp.message_received"
CREDENTIAL_TYPE = "whatsapp_cloud"
ROUTING_FIELD = "phone_number_id"
SIGNATURE_HEADER = "x-hub-signature-256"
_MODULE = "oc8_capa_whatsapp_client"

#: Message types that start nothing: the customer's reaction to a message,
#: Meta's notices (a changed number) and what the Cloud API cannot show.
SKIPPED_TYPES = frozenset({"reaction", "system", "unsupported", "ephemeral"})
#: Types that carry media the agent can fetch with whatsapp_get_media.
MEDIA_TYPES = frozenset({"image", "document", "audio", "video", "sticker"})
#: Types whose payload can hold text (`contains` can match them).
TEXT_TYPES = frozenset({"text", "image", "document", "video", "interactive", "button", "location"})
#: Message ids are short: anything longer is not Meta's.
_WAMID = re.compile(r"wamid\.[A-Za-z0-9+/=_-]{1,500}")
_MEDIA_ID = re.compile(r"[0-9A-Za-z_-]{1,128}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")
#: The most text of one message the payload keeps (WhatsApp's own limit).
MAX_TEXT = 4096


def _load_client() -> ModuleType:
    loaded = sys.modules.get(_MODULE)
    if loaded is not None:
        return loaded
    path = Path(__file__).resolve().parents[1] / "mcp_bridge" / "client.py"
    spec = importlib.util.spec_from_file_location(_MODULE, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[_MODULE]
        raise
    return module


client = _load_client()


# --- helpers ----------------------------------------------------------------------


def one_line(value: Any, limit: int = 200) -> str:
    """Text from a customer as one line, cut: nothing a name says can add a
    line to what the model reads."""
    return " ".join(_CONTROL.sub(" ", str(value if value is not None else "")).split())[:limit]


def _number(value: Any) -> str:
    """A phone number as typed into a setting ("+49 170 ...") as WhatsApp's
    digits, or "" when it is none."""
    digits = re.sub(r"[\s()+.-]", "", str(value or ""))
    return digits if client.WA_ID.fullmatch(digits) else ""


def _listed(value: Any) -> list[str]:
    items = value if isinstance(value, list) else str(value or "").split(",")
    return [str(i).strip() for i in items if str(i).strip()]


def _document(body: bytes) -> dict[str, Any] | None:
    try:
        found = json.loads(body)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _values(document: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """Every `entry[].changes[].value` of a delivery."""
    entries = document.get("entry")
    for entry in entries if isinstance(entries, list) else []:
        changes = entry.get("changes") if isinstance(entry, Mapping) else None
        for change in changes if isinstance(changes, list) else []:
            value = change.get("value") if isinstance(change, Mapping) else None
            if isinstance(value, Mapping):
                yield value


def _phone_number_id(value: Mapping[str, Any]) -> str:
    metadata = value.get("metadata")
    found = metadata.get("phone_number_id") if isinstance(metadata, Mapping) else None
    found = str(found) if isinstance(found, str | int) and not isinstance(found, bool) else ""
    return found if client.GRAPH_ID.fullmatch(found) else ""


# --- the call ---------------------------------------------------------------------


def route(headers: Mapping[str, str], body: bytes) -> str | None:
    """The phone number id the call CLAIMS to be for, unverified. Never used
    to decide anything; core then verifies only the login with that id."""
    document = _document(body)
    if document is None:
        return None
    for value in _values(document):
        found = _phone_number_id(value)
        if found:
            return found
    return None


def _header(headers: Mapping[str, str], name: str) -> str:
    for key, value in headers.items():
        if str(key).lower() == name:
            return str(value)
    return ""


def verify(headers: Mapping[str, str], body: bytes, credential: dict[str, str]) -> bool:
    """Whether Meta signed this body with the login's app secret. Fails
    closed on anything it cannot check."""
    secret = str(credential.get("app_secret") or "")
    sent = _header(headers, SIGNATURE_HEADER)
    if not secret or not sent.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sent.encode(), expected.encode())


def handshake(query: Mapping[str, str], credential: Mapping[str, Any]) -> str | None:
    """Meta's subscription check: the `hub.challenge` to echo when
    `hub.mode` is `subscribe` and `hub.verify_token` is the login's verify
    token, else None. Core checks the challenge before echoing it."""
    token = str(credential.get("verify_token") or "")
    if not token or query.get("hub.mode") != "subscribe":
        return None
    sent = str(query.get("hub.verify_token") or "")
    if not hmac.compare_digest(sent.encode(), token.encode()):
        return None
    challenge = query.get("hub.challenge")
    return challenge if isinstance(challenge, str) and challenge else None


def _text_of(kind: str, message: Mapping[str, Any]) -> str | None:
    part = message.get(kind)
    part = part if isinstance(part, Mapping) else {}
    found: Any = None
    if kind == "text":
        found = part.get("body")
    elif kind == "button":
        found = part.get("text")
    elif kind == "interactive":
        reply = part.get("button_reply") or part.get("list_reply")
        found = reply.get("title") if isinstance(reply, Mapping) else None
    elif kind == "location":
        place = ", ".join(str(part[k]) for k in ("name", "address") if part.get(k))
        spot = [str(part[k]) for k in ("latitude", "longitude") if part.get(k) is not None]
        where = ", ".join(spot)
        found = f"{place} ({where})" if place and where else place or where
    return str(found)[:MAX_TEXT] if isinstance(found, str | int | float) and found != "" else None


def _payload(message: Mapping[str, Any], profile_name: str) -> dict[str, Any] | None:
    sender = message.get("from")
    wamid = message.get("id")
    kind = message.get("type")
    if not isinstance(sender, str) or not client.WA_ID.fullmatch(sender):
        return None
    if not isinstance(wamid, str) or not _WAMID.fullmatch(wamid):
        return None
    if not isinstance(kind, str) or not kind or kind in SKIPPED_TYPES:
        return None
    part = message.get(kind)
    part = part if isinstance(part, Mapping) else {}
    media_id = part.get("id") if kind in MEDIA_TYPES else None
    media_id = media_id if isinstance(media_id, str) and _MEDIA_ID.fullmatch(media_id) else None
    mime = part.get("mime_type") if media_id else None
    caption = part.get("caption") if kind in MEDIA_TYPES else None
    context = message.get("context")
    context_id = context.get("id") if isinstance(context, Mapping) else None
    timestamp = message.get("timestamp")
    return {
        "from": sender,
        "profile_name": one_line(profile_name, 100) or None,
        "type": one_line(kind, 30),
        "text": _text_of(kind, message),
        "caption": str(caption)[:MAX_TEXT] if isinstance(caption, str) and caption else None,
        "media_id": media_id,
        "mime_type": one_line(mime, 100) if isinstance(mime, str) and mime else None,
        "context_id": context_id
        if isinstance(context_id, str) and _WAMID.fullmatch(context_id)
        else None,
        "timestamp": one_line(timestamp, 20) if isinstance(timestamp, str | int) else None,
        "message_id": wamid,
    }


def _profiles(value: Mapping[str, Any]) -> dict[str, str]:
    contacts = value.get("contacts")
    names: dict[str, str] = {}
    for contact in contacts if isinstance(contacts, list) else []:
        if not isinstance(contact, Mapping):
            continue
        profile = contact.get("profile")
        name = profile.get("name") if isinstance(profile, Mapping) else None
        if isinstance(contact.get("wa_id"), str) and isinstance(name, str):
            names[contact["wa_id"]] = name
    return names


def parse(body: bytes, credential: dict[str, str]) -> list[PolledEvent]:
    """The verified delivery's events: one per customer message to the
    login's own number. No network."""
    document = _document(body)
    if document is None:
        return []
    own = str(credential.get("phone_number_id") or "").strip()
    events: list[PolledEvent] = []
    for value in _values(document):
        if not own or _phone_number_id(value) != own:
            continue
        names = _profiles(value)
        messages = value.get("messages")
        for message in messages if isinstance(messages, list) else []:
            if not isinstance(message, Mapping):
                continue
            payload = _payload(message, names.get(str(message.get("from")), ""))
            if payload is None:
                continue
            kind = payload["type"]
            events.append(
                PolledEvent(
                    delivery_id=payload["message_id"],
                    payload=payload,
                    summary=render_summary(payload),
                    conversation=ConversationRef(
                        key=payload["from"],
                        text=payload["text"] or payload["caption"] or f"[{kind}]",
                        kind="text" if kind == "text" else "media",
                        external_id=payload["message_id"],
                    ),
                )
            )
    return events


def render_summary(payload: Mapping[str, Any]) -> str:
    """The plain text the agent's run receives for a new message: who wrote,
    what kind of message, the ids the tools take, and last its text, every
    line quoted with "> ". Every value above the text is one line and cut,
    so nothing a message says can pass for one of them. Short on purpose:
    the conversation's history block carries what came before."""
    sender = one_line(payload.get("from"), 20)
    name = one_line(payload.get("profile_name"), 100)
    kind = one_line(payload.get("type"), 30)
    lines = [
        "Platform: WhatsApp",
        f"From: {name} (+{sender})" if name else f"From: +{sender}",
        f"Type: {kind}",
        f"Message id: {one_line(payload.get('message_id'), 520)}",
    ]
    if payload.get("context_id"):
        lines.append(f"In reply to message: {one_line(payload.get('context_id'), 520)}")
    if payload.get("media_id"):
        media = one_line(payload.get("media_id"), 130)
        mime = one_line(payload.get("mime_type"), 100)
        if kind == "audio":
            lines.append(f"Voice message — fetch it with whatsapp_get_media (media id {media})")
        else:
            shown = f"{media} ({mime})" if mime else media
            lines.append(f"Media: {shown} — fetch it with whatsapp_get_media")
    lines.append(f"To answer, call whatsapp_send_message with to={sender}.")
    text = payload.get("text") or payload.get("caption")
    if text:
        lines.append("Text:" if payload.get("text") else "Caption:")
        lines += [f"> {line}" for line in str(text).splitlines() or [""]]
    return "\n".join(lines)


# --- trigger settings -------------------------------------------------------------


def merge(configs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Several triggers' settings as one (core needs both or neither of
    `merge` and `match`; a pushed event never uses the merged form)."""
    types: list[str] = []
    for config in configs:
        types += [t for t in _listed(config.get("message_types")) if t not in types]
    return {"message_types": types, "rules": [dict(c) for c in configs]}


def match(config: Mapping[str, Any], payload: Mapping[str, Any]) -> bool:
    """Whether a trigger with these settings wants this message: of a type it
    lists (any when none), containing its text (in the text or caption, case
    ignored), and not from a number it ignores."""
    ignored = {_number(i) for i in _listed(config.get("ignore_from"))} - {""}
    if str(payload.get("from") or "") in ignored:
        return False
    types = _listed(config.get("message_types"))
    # A tap on a template's quick-reply button arrives as type `button`; to a
    # person it is the same as a button or list reply.
    kind = payload.get("type")
    kind = "interactive" if kind == "button" else kind
    if types and kind not in types:
        return False
    wanted = str(config.get("contains") or "").strip().lower()
    if wanted:
        said = f"{payload.get('text') or ''}\n{payload.get('caption') or ''}".lower()
        if wanted not in said:
            return False
    return True


def check(config: Mapping[str, Any]) -> str | None:
    """Why a trigger's settings are refused as a whole."""
    types = _listed(config.get("message_types"))
    if str(config.get("contains") or "").strip() and types and not set(types) & TEXT_TYPES:
        return (
            "Only messages containing a text can never match voice messages, contacts or "
            "other messages without text: add a type with text, or clear the text filter."
        )
    bad = [i for i in _listed(config.get("ignore_from")) if not _number(i)]
    if bad:
        return (
            "Enter the numbers to ignore in international form, such as +49 170 1234567: "
            f"{one_line(bad[0], 40)} is not one."
        )
    return None


def register(contrib: Any) -> None:
    contrib.add_webhook_source(
        EVENT_TYPE,
        verify,
        parse,
        credential_type=CREDENTIAL_TYPE,
        merge=merge,
        match=match,
        check=check,
        routing_field=ROUTING_FIELD,
        route=route,
        handshake=handshake,
    )
