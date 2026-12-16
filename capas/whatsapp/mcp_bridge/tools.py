"""The six WhatsApp tools: their schemas and handlers.

Every argument is checked before anything is sent, so a refused call makes
no HTTP request. Results are plain JSON; `whatsapp_get_media` returns a
`FileContent`, which `__main__` sends as MCP binary content and core keeps
as a file of the run.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from mcp.types import Tool

from . import client as api
from .client import MAX_MEDIA_BYTES, Client, WhatsAppError

#: `to`: E.164 digits without the `+`.
_TO = re.compile(r"[1-9][0-9]{6,14}")
#: A WhatsApp message id as webhooks and sends name it.
_WAMID = re.compile(r"wamid\.[A-Za-z0-9+/=_-]{1,500}")
_TEMPLATE_NAME = re.compile(r"[a-z0-9_]{1,512}")
_LANGUAGE = re.compile(r"[a-z]{2,3}(?:_[A-Za-z]{2,4})?")
_MIME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,127}")
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")

MAX_TEXT = 4096
MAX_FILES = 10
MAX_CAPTION = 1024
MAX_TEMPLATE_PARAMETERS = 20
MAX_TEMPLATE_PARAMETER = 1024
#: A reaction is one emoji; a ZWJ sequence (a family, a flag) runs to a
#: dozen code points, so this bounds length without parsing emoji.
MAX_EMOJI = 16

#: The media types WhatsApp sends as each kind of message. Anything else
#: goes as a document, uploaded as `application/octet-stream`.
_KINDS: dict[str, frozenset[str]] = {
    "image": frozenset({"image/jpeg", "image/png"}),
    "video": frozenset({"video/mp4", "video/3gpp"}),
    "audio": frozenset({"audio/aac", "audio/amr", "audio/mpeg", "audio/mp4", "audio/ogg"}),
    "document": frozenset(
        {
            "text/plain",
            "application/pdf",
            "application/msword",
            "application/vnd.ms-excel",
            "application/vnd.ms-powerpoint",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }
    ),
}
_GENERIC = "application/octet-stream"
_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/3gpp": ".3gp",
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "text/plain": ".txt",
    "application/pdf": ".pdf",
}


@dataclass(frozen=True)
class FileContent:
    """A tool result that is a file. `__main__.py` sends it as MCP binary
    content, which core keeps as a file of the run; the model reads
    `details` and core's reference to the file, never the bytes."""

    name: str
    mime_type: str
    data: bytes
    details: dict[str, Any]


@dataclass(frozen=True)
class _File:
    name: str
    data: bytes
    mime: str
    kind: str


_shared: dict[tuple[str, str, str], Client] = {}


def _client() -> Client:
    """The bridge process's one client, so its connection pool is reused
    from call to call (`__main__` closes it when the bridge ends). A new one
    when the login in the environment is another."""
    key = (
        os.environ.get(api.PHONE_NUMBER_ID_ENV, ""),
        os.environ.get(api.WABA_ID_ENV, ""),
        os.environ.get(api.ACCESS_TOKEN_ENV, ""),
    )
    found = _shared.get(key)
    if found is None:
        found = Client()
        _shared.clear()
        _shared[key] = found
    return found


async def close() -> None:
    for each in _shared.values():
        await each.aclose()
    _shared.clear()


# --- argument checks ----------------------------------------------------------


def _refuse(message: str) -> WhatsAppError:
    return WhatsAppError(message, code="bad_request")


def _to(args: dict[str, Any]) -> str:
    value = args.get("to")
    if not isinstance(value, str) or not _TO.fullmatch(value):
        raise _refuse(
            "`to` must be the customer's number in international form, digits only, "
            "without '+' or spaces (for example 4917012345678)."
        )
    return value


def _wamid(args: dict[str, Any]) -> str:
    value = args.get("message_id")
    if not isinstance(value, str) or not _WAMID.fullmatch(value):
        raise _refuse("`message_id` must be a WhatsApp message id starting with 'wamid.'.")
    return value


def _optional_text(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _refuse(f"`{name}` must be text.")
    return value


def _mime(value: Any) -> str:
    """The bare, lowercased media type, or the generic one when it is not one."""
    raw = str(value or "").split(";", 1)[0].strip().lower()
    return raw if _MIME.fullmatch(raw) else _GENERIC


def _kind(mime: str) -> str:
    return next((kind for kind, types in _KINDS.items() if mime in types), "document")


def _file_name(value: Any) -> str:
    name = "".join(ch for ch in str(value or "") if ch.isprintable() and ch not in '"\\/')
    return name.strip(" .")[:200] or "file"


def _file(value: Any) -> _File:
    """The file core put in place of a run-file id (`x-oc8-file`)."""
    if not isinstance(value, dict) or not value.get("content_base64"):
        raise _refuse(
            "Each entry of `files` must be the id of a file of this run (from a tool that "
            "returned one, or write_output_file)."
        )
    try:
        data = base64.b64decode(str(value["content_base64"]), validate=True)
    except (binascii.Error, ValueError):
        raise _refuse("A file could not be read.") from None
    if not data:
        raise _refuse("A file is empty.")
    if len(data) > MAX_MEDIA_BYTES:
        raise api.fail("too_large")
    mime = _mime(value.get("mime_type"))
    kind = _kind(mime)
    if mime not in _KINDS[kind]:
        mime = _GENERIC
    return _File(name=_file_name(value.get("name")), data=data, mime=mime, kind=kind)


def _chunks(text: str) -> list[str]:
    """`text` in pieces of at most 4096 characters, cut at a line break or a
    space in the second half of a piece when there is one."""
    pieces: list[str] = []
    rest = text
    while len(rest) > MAX_TEXT:
        window = rest[: MAX_TEXT + 1]
        cut = window.rfind("\n")
        if cut < MAX_TEXT // 2:
            cut = window.rfind(" ")
        if cut < MAX_TEXT // 2:
            pieces.append(rest[:MAX_TEXT])
            rest = rest[MAX_TEXT:]
        else:
            pieces.append(rest[:cut])
            rest = rest[cut + 1 :]
    pieces.append(rest)
    return [piece for piece in pieces if piece.strip()]


def _base(to: str) -> dict[str, Any]:
    return {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to}


def _sent_id(answer: dict[str, Any]) -> str:
    messages = answer.get("messages")
    first = messages[0] if isinstance(messages, list) and messages else None
    handle = first.get("id") if isinstance(first, dict) else None
    if not isinstance(handle, str) or not handle:
        raise api.fail("unreachable")
    return handle


def _ids(to: str, ids: list[str]) -> dict[str, Any]:
    """`message_ids` first: core reads the sent message's id from the first
    JSON object of the result."""
    return {"message_ids": ids, "message_id": ids[0], "to": to}


# --- handlers -------------------------------------------------------------------


async def send_message(args: dict[str, Any]) -> dict[str, Any]:
    to = _to(args)
    text = _optional_text(args, "text")
    caption = _optional_text(args, "caption").strip()
    raw_files = args.get("files") or []
    if not isinstance(raw_files, list):
        raise _refuse("`files` must be a list of run file ids.")
    if len(raw_files) > MAX_FILES:
        raise _refuse(f"At most {MAX_FILES} files go in one call; send the rest in another.")
    files = [_file(value) for value in raw_files]
    chunks = _chunks(text) if text.strip() else []
    if not chunks and not files:
        raise _refuse("Give a `text`, one or more `files`, or both.")
    if caption:
        if chunks:
            raise _refuse("Give either `text` or `caption`: with text, files go without a caption.")
        if not files or files[0].kind == "audio":
            raise _refuse("A `caption` needs an image, video or document as the first file.")
        if len(caption) > MAX_CAPTION:
            raise _refuse(f"`caption` is longer than {MAX_CAPTION} characters.")
    wa = _client()
    total = len(chunks) + len(files)
    ids: list[str] = []
    try:
        for chunk in chunks:
            payload = {**_base(to), "type": "text", "text": {"body": chunk, "preview_url": False}}
            ids.append(_sent_id(await wa.post_message(payload)))
        for index, file in enumerate(files):
            media: dict[str, Any] = {"id": await wa.upload_media(file.data, file.mime, file.name)}
            if file.kind == "document":
                media["filename"] = file.name
            if index == 0 and caption:
                media["caption"] = caption
            payload = {**_base(to), "type": file.kind, file.kind: media}
            ids.append(_sent_id(await wa.post_message(payload)))
    except WhatsAppError as exc:
        if not ids:
            raise
        delivered = json.dumps({"message_ids": ids, "message_id": ids[0]})
        raise WhatsAppError(
            f"{exc} Already delivered {len(ids)} of {total} messages before this failure; "
            f"the rest were not sent: {delivered}",
            code=exc.code,
        ) from None
    return _ids(to, ids)


async def send_template(args: dict[str, Any]) -> dict[str, Any]:
    to = _to(args)
    name = args.get("name")
    if not isinstance(name, str) or not _TEMPLATE_NAME.fullmatch(name):
        raise _refuse(
            "`name` must be an approved template's name: lowercase letters, digits and '_'."
        )
    language = args.get("language")
    if not isinstance(language, str) or not _LANGUAGE.fullmatch(language):
        raise _refuse("`language` must be the template's language code, such as en or en_US.")
    parameters = args.get("parameters")
    if parameters is None:
        parameters = []
    if not isinstance(parameters, list):
        raise _refuse("`parameters` must be a list of texts, in placeholder order.")
    if len(parameters) > MAX_TEMPLATE_PARAMETERS:
        raise _refuse(f"A template takes at most {MAX_TEMPLATE_PARAMETERS} parameters.")
    for value in parameters:
        if not isinstance(value, str) or not value.strip():
            raise _refuse("Each template parameter must be a non-empty text.")
        if len(value) > MAX_TEMPLATE_PARAMETER:
            raise _refuse(
                f"A template parameter is longer than {MAX_TEMPLATE_PARAMETER} characters."
            )
    template: dict[str, Any] = {"name": name, "language": {"code": language}}
    if parameters:
        template["components"] = [
            {"type": "body", "parameters": [{"type": "text", "text": p} for p in parameters]}
        ]
    answer = await _client().post_message({**_base(to), "type": "template", "template": template})
    return _ids(to, [_sent_id(answer)])


async def react(args: dict[str, Any]) -> dict[str, Any]:
    to = _to(args)
    message_id = _wamid(args)
    emoji = _optional_text(args, "emoji").strip()
    if len(emoji) > MAX_EMOJI or any(
        ch.isascii() and (ch.isalnum() or ch.isspace()) for ch in emoji
    ):
        raise _refuse("`emoji` must be one emoji, or empty to remove the reaction.")
    payload = {
        **_base(to),
        "type": "reaction",
        "reaction": {"message_id": message_id, "emoji": emoji},
    }
    await _client().post_message(payload)
    return {"to": to, "reacted_to": message_id, "emoji": emoji, "removed": not emoji}


async def mark_read(args: dict[str, Any]) -> dict[str, Any]:
    message_id = _wamid(args)
    await _client().post_message(
        {"messaging_product": "whatsapp", "status": "read", "message_id": message_id}
    )
    return {"read": True, "message_id": message_id}


async def get_media(args: dict[str, Any]) -> FileContent:
    media_id = args.get("media_id")
    wa = _client()
    info = await wa.media_info(media_id if isinstance(media_id, str) else "")
    size = info.get("file_size")
    if isinstance(size, str) and size.isdigit():
        size = int(size)
    if isinstance(size, int) and not isinstance(size, bool) and size > MAX_MEDIA_BYTES:
        raise api.fail("too_large")
    data = await wa.download(str(info.get("url") or ""))
    mime = _mime(info.get("mime_type"))
    name = f"whatsapp-{media_id}{_EXTENSIONS.get(mime, '')}"
    details = {"media_id": media_id, "name": name, "mime_type": mime, "size": len(data)}
    return FileContent(name=name, mime_type=mime, data=data, details=details)


def _placeholders(template: dict[str, Any]) -> int:
    components = template.get("components")
    for component in components if isinstance(components, list) else []:
        if isinstance(component, dict) and str(component.get("type", "")).upper() == "BODY":
            return len(set(_PLACEHOLDER.findall(str(component.get("text") or ""))))
    return 0


def _short(value: Any) -> str:
    return " ".join(str(value or "").split())[:200]


async def list_templates(args: dict[str, Any]) -> dict[str, Any]:
    found = await _client().templates()
    templates = [
        {
            "name": _short(t.get("name")),
            "language": _short(t.get("language")),
            "category": _short(t.get("category")),
            "status": _short(t.get("status")),
            "body_parameters": _placeholders(t),
            "usable": t.get("status") == "APPROVED",
        }
        for t in found
    ]
    return {"templates": templates}


# --- schemas --------------------------------------------------------------------

_TO_SCHEMA = {
    "type": "string",
    "pattern": "^[1-9][0-9]{6,14}$",
    "description": "The customer's number: international form, digits only, no '+'.",
}
_WAMID_SCHEMA = {
    "type": "string",
    "pattern": "^wamid\\.",
    "description": "A WhatsApp message id (starts with 'wamid.').",
}

TOOLS: list[Tool] = [
    Tool(
        name="whatsapp_send_message",
        description=(
            "Send a WhatsApp message to a customer: text (split into 4096-character "
            "messages) and up to 10 files, each sent as an image, video, audio or document "
            "by its type. Text goes first, then the files. Works only within 24 hours of "
            "the customer's last message; outside it, use whatsapp_send_template."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "to": _TO_SCHEMA,
                "text": {"type": "string", "description": "The message text."},
                "files": {
                    "type": "array",
                    "maxItems": MAX_FILES,
                    "description": "Run file ids to send, at most 25 MiB each.",
                    "items": {"type": "string", "x-oc8-file": True},
                },
                "caption": {
                    "type": "string",
                    "maxLength": MAX_CAPTION,
                    "description": (
                        "A caption for the first file, only when there is no text. Not for audio."
                    ),
                },
            },
            "required": ["to"],
        },
    ),
    Tool(
        name="whatsapp_send_template",
        description=(
            "Send an approved message template to a customer. The only way to write "
            "first, or after the 24-hour window closed. See whatsapp_list_templates."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "to": _TO_SCHEMA,
                "name": {"type": "string", "description": "The template's name."},
                "language": {
                    "type": "string",
                    "description": "The template's language code, such as en or de.",
                },
                "parameters": {
                    "type": "array",
                    "maxItems": MAX_TEMPLATE_PARAMETERS,
                    "items": {"type": "string", "maxLength": MAX_TEMPLATE_PARAMETER},
                    "description": "Texts for the body placeholders {{1}}, {{2}}, ... in order.",
                },
            },
            "required": ["to", "name", "language"],
        },
    ),
    Tool(
        name="whatsapp_react",
        description="React to a customer's message with an emoji; an empty emoji removes it.",
        input_schema={
            "type": "object",
            "properties": {
                "to": _TO_SCHEMA,
                "message_id": _WAMID_SCHEMA,
                "emoji": {"type": "string", "description": "One emoji, or empty to remove."},
            },
            "required": ["to", "message_id", "emoji"],
        },
    ),
    Tool(
        name="whatsapp_mark_read",
        description="Mark a customer's message as read (the blue ticks).",
        input_schema={
            "type": "object",
            "properties": {"message_id": _WAMID_SCHEMA},
            "required": ["message_id"],
        },
    ),
    Tool(
        name="whatsapp_get_media",
        description=(
            "Fetch an image, voice note, video or document a customer sent, by its media "
            "id, as a file of this run (at most 25 MiB)."
        ),
        input_schema={
            "type": "object",
            "properties": {"media_id": {"type": "string", "description": "The media id."}},
            "required": ["media_id"],
        },
    ),
    Tool(
        name="whatsapp_list_templates",
        description=(
            "List the account's message templates with language, category, status and "
            "the number of body parameters. Only usable (APPROVED) ones can be sent."
        ),
        input_schema={"type": "object", "properties": {}},
    ),
]

CALL_HANDLERS: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]] = {
    "whatsapp_send_message": send_message,
    "whatsapp_send_template": send_template,
    "whatsapp_react": react,
    "whatsapp_mark_read": mark_read,
    "whatsapp_get_media": get_media,
    "whatsapp_list_templates": list_templates,
}
