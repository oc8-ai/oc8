"""Files across the tool boundary, the bridge's half (oc8's manifest reference,
"Files in and out of a tool").

A tool returns a file as `FileContent`; `__main__.py` sends it as MCP binary
content, which core keeps as a file of the run. A tool takes a file through a
parameter marked `x-oc8-file`; core resolves the run file id the model passed
there to `{file_id, name, mime_type, size, content_base64}` before the call
arrives, so `attachment_files` only ever decodes what core handed over.
"""

from __future__ import annotations

import base64
import binascii
import mimetypes
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

#: Graph takes a request of at most 4 MB, and an inline attachment travels
#: base64-encoded (4 bytes for every 3): the attachments' encoded content may
#: be 2.9 MB together, leaving room for the rest of the request. That is
#: about 2.1 MB of files. Larger ones need an upload session, which these
#: tools do not open.
MAX_INLINE_BASE64_BYTES = int(2.9 * 1024 * 1024)

_MEDIA_TYPE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}"
)
_UNSAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\]+")


#: Office documents by extension: `mimetypes` knows them only from the
#: host's mime tables, which a slim bridge image may not have.
_OFFICE_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def safe_name(name: object, fallback: str = "file") -> str:
    """A file name with no path in it: separators and control characters
    become `_`, and a name that leaves nothing usable gets `fallback`."""
    cleaned = _UNSAFE_NAME.sub("_", str(name or "")).strip()
    return fallback if cleaned.strip("._ ") == "" else cleaned


def media_type_of(name: str, declared: object = "") -> str:
    """The type a downloaded file is kept as: the one the far side declared
    when it is a real media type, else the one its extension names."""
    mime = str(declared or "").split(";", 1)[0].strip().lower()
    if mime and mime != "application/octet-stream" and _MEDIA_TYPE.fullmatch(mime):
        return mime
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in name else ""
    return _OFFICE_TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"


@dataclass(frozen=True)
class FileContent:
    """A tool result that is a file; the model reads `details` and core's
    reference to the file, never the bytes."""

    name: str
    mime_type: str
    data: bytes
    details: dict[str, Any]


#: The `attachments` parameter of a tool that sends mail.
ATTACHMENTS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "description": (
        "Files to attach, at most about 2 MB together: each is {file} with the id of a file "
        "of this run (from mail_get_attachment or write_output_file); `name` and "
        "`type` override the file's."
    ),
    "items": {
        "type": "object",
        "properties": {
            "file": {"type": "string", "description": "A run file's id.", "x-oc8-file": True},
            "name": {"type": "string"},
            "type": {"type": "string"},
        },
        "required": ["file"],
    },
}


def attachment_files(items: Sequence[Any] | None) -> list[tuple[str, str, bytes]]:
    """`(name, media type, bytes)` for each attachment core resolved."""
    out: list[tuple[str, str, bytes]] = []
    total = 0
    for item in items or []:
        file = item.get("file") if isinstance(item, dict) else None
        if not isinstance(file, dict):
            raise RuntimeError(
                "An attachment's `file` is a run file id that oc8 turns into the file; "
                "this one reached the tool unresolved."
            )
        name = _UNSAFE_NAME.sub("_", str(item.get("name") or file.get("name") or "")).strip()
        if not name:
            raise RuntimeError("Each attachment needs a name.")
        try:
            data = base64.b64decode(str(file.get("content_base64") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise RuntimeError(f"The content of {name!r} is not valid base64.") from None
        total += 4 * -(-len(data) // 3)
        if total > MAX_INLINE_BASE64_BYTES:
            raise RuntimeError(
                "Graph takes attachments in one request only up to 2.9 MB together as base64, "
                f"about 2.1 MB of files; {name!r} goes over. Send larger files another way, "
                "for example as a link."
            )
        mime = str(item.get("type") or file.get("mime_type") or "")
        if mime and not _MEDIA_TYPE.fullmatch(mime):
            raise RuntimeError(f"The type of {name!r} is not a media type.")
        mime = mime or mimetypes.guess_type(name)[0] or "application/octet-stream"
        out.append((name, mime, data))
    return out


#: The `file` parameter of a tool that puts a file's bytes somewhere.
UPLOAD_FILE_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "The file to upload: its path in the run's workspace (for example "
        "/workspace/output/report.pptx) or the id of a file of this run. Use this or "
        "`content`, not both."
    ),
    "x-oc8-file": True,
}


def upload_bytes_of(args: dict[str, Any]) -> tuple[bytes, str | None, str | None]:
    """`(bytes, name, media type)` to upload: from `file`, a run file core
    resolved (name and type are the file's), or from `content`, text (neither
    is known). Exactly one of the two."""
    file, content = args.get("file"), args.get("content")
    # An empty `content` beside a `file` is no second source: a model fills
    # every parameter it sees, and "" is how it leaves one blank.
    if file not in (None, "") and content not in (None, ""):
        raise RuntimeError("Pass either `file` or `content`, not both.")
    if file in (None, ""):
        if content in (None, ""):
            raise RuntimeError(
                "Pass `file` (a workspace path or a run file id) or `content` (text)."
            )
        if not isinstance(content, str):
            raise RuntimeError("`content` is text; pass a binary file as `file`.")
        return content.encode(), None, None
    if not isinstance(file, dict):
        raise RuntimeError(
            "`file` is a workspace path or a run file id that oc8 turns into the file; "
            "this one reached the tool unresolved."
        )
    try:
        data = base64.b64decode(str(file.get("content_base64") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise RuntimeError("The file's content is not valid base64.") from None
    name = safe_name(file.get("name"))
    return data, name, media_type_of(name, file.get("mime_type"))
