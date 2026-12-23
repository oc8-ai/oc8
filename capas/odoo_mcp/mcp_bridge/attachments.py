"""Files: the attachments of a record, and those kept in a field of it.

A file is untrusted. Its declared type decides only how it is shown; an image
has to look like one as well, and a PDF is parsed in a process of its own.
Whoever reads an attachment must be allowed to read `ir.attachment` and the
model it belongs to. A file in a field is read through that field's model; the
fields of an attachment hold the attachment itself and are treated as such.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mcp_bridge.arguments import check_record_id
from mcp_bridge.backend import Backend
from mcp_bridge.errors import (
    OdooAnswerTooLarge,
    OdooRecordMissing,
    OdooRefused,
)
from mcp_bridge.fields import binary_uri, check_not_closed, rows_by_id, unexpected_answer
from mcp_bridge.owned import ATTACHMENT
from mcp_bridge.owners import check_rows
from mcp_bridge.pdf import read_pdf
from mcp_bridge.reads import search_records
from mcp_bridge.related import readable_fields
from mcp_bridge.tasks import together
from mcp_bridge.writes import changed_ids, check_record_exists, latest_start

#: An answer of Odoo may have 16 MiB, and base64 makes a file a third larger.
#: The same limit holds for uploads, so what was uploaded can be read again.
MAX_FILE_BYTES = 11 * 1024 * 1024
MAX_TEXT_CHARS = 100_000
MAX_LISTED = 100

ATTACHMENT_URI = re.compile(r"odoo://attachment/([0-9]{1,10})", re.ASCII)
FIELD_URI = re.compile(r"odoo://([a-z0-9_.]+)/record/([0-9]{1,10})/([A-Za-z0-9_]+)", re.ASCII)

UNKNOWN_TYPE = "application/octet-stream"
PDF = "application/pdf"
#: What a model can look at, by the bytes such a file starts with.
_IMAGES = {
    "image/png": re.compile(rb"\x89PNG\r\n\x1a\n"),
    "image/jpeg": re.compile(rb"\xff\xd8\xff"),
    "image/gif": re.compile(rb"GIF8[79]a"),
    "image/webp": re.compile(rb"RIFF.{4}WEBP", re.DOTALL),
}
_TEXT_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "application/javascript",
        "application/csv",
        "application/x-yaml",
        "application/yaml",
        "application/toml",
        "application/sql",
    }
)
_TOO_LARGE = f"The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB"


@dataclass(frozen=True, slots=True)
class File:
    """`data` is None when the content was not fetched; `missing` says why."""

    uri: str
    name: str | None
    mimetype: str
    size: int | None
    path: str
    data: bytes | None = field(default=None, repr=False)
    missing: str | None = None


@dataclass(frozen=True, slots=True)
class FileAnswer:
    """The tool's structured result and, beside it, an image."""

    result: dict[str, Any]
    image: bytes | None = field(default=None, repr=False)


async def read_attachment(
    backend: Backend, uri: str | None = None, attachment_id: int | None = None
) -> FileAnswer:
    if (uri is None) == (attachment_id is None):
        raise OdooRefused("Pass exactly one of uri or attachment_id")
    if attachment_id is not None:
        file = await read_file(backend, attachment_id, only_shown=True)
    elif found := ATTACHMENT_URI.fullmatch(uri or ""):
        file = await read_file(backend, int(found[1]), only_shown=True)
    elif found := FIELD_URI.fullmatch(uri or ""):
        file = await read_field(backend, found[1], int(found[2]), found[3])
    else:
        raise OdooRefused(
            "Pass an odoo://attachment/{id} or odoo://{model}/record/{id}/{field} URI"
        )
    shown = await _shown(file)
    return FileAnswer(
        {
            "uri": file.uri,
            "name": file.name,
            "mimetype": file.mimetype,
            "size": file.size,
            "kind": shown.kind,
            "text": shown.text,
            "truncated": shown.truncated,
            "download_url": backend.download_url(file.path),
            "note": shown.note,
        },
        file.data if shown.kind == "image" else None,
    )


async def list_record_attachments(backend: Backend, model: str, record_id: int) -> dict[str, Any]:
    await backend.check_access(model, "read")
    check_record_id(record_id)
    await check_rows(backend, model, [record_id])
    # Files kept in a field of the record are not attachments a person added.
    domain = [["res_model", "=", model], ["res_id", "=", record_id], ["res_field", "=", False]]
    shown = ["name", "mimetype", "file_size", "type", "create_date"]
    _, found = await together(
        [
            check_record_exists(backend, model, record_id, {}),
            search_records(
                backend,
                ATTACHMENT,
                domain,
                shown,
                MAX_LISTED,
                order="id desc",
                owner_checked=True,
            ),
        ]
    )
    total = found["total"]
    notes = [found["note"]]
    if total > MAX_LISTED:
        notes.append(
            f"Only the newest {MAX_LISTED} of {total} are listed. Use search_records on "
            f"{ATTACHMENT} for the others."
        )
    return {
        "model": model,
        "record_id": record_id,
        "attachments": [
            {
                "id": row["id"],
                "name": row.get("name") or "",
                "mimetype": row.get("mimetype") or None,
                "size": _size(row),
                "type": row.get("type") or "binary",
                "create_date": row.get("create_date") or None,
                "uri": f"odoo://attachment/{row['id']}",
            }
            for row in found["records"]
        ],
        "total": total,
        "note": " ".join(note for note in notes if note) or None,
    }


async def upload_attachment(
    backend: Backend, model: str, record_id: int, name: str, data: str, mimetype: str | None = None
) -> dict[str, Any]:
    start_by = latest_start()
    # The right to change the record, as Odoo itself asks for.
    await backend.check_access(model, "write")
    await backend.check_access(ATTACHMENT, "create")
    check_record_id(record_id)
    if not name.strip():
        raise OdooRefused("The file needs a name")
    size = await asyncio.to_thread(_checked_size, data)
    await check_rows(backend, model, [record_id], "write")
    await check_record_exists(backend, model, record_id, {})
    values = {"name": name, "datas": data, "res_model": model, "res_id": record_id}
    if mimetype:
        values["mimetype"] = mimetype
    answer = await backend.call(ATTACHMENT, "create", [values], {}, write=True, start_by=start_by)
    (attachment_id,) = changed_ids(answer, 1)
    return {
        "success": True,
        "attachment_id": attachment_id,
        "uri": f"odoo://attachment/{attachment_id}",
        "name": name,
        "size": size,
        "message": f"Attached {name} to {model} record {record_id}",
    }


def _checked_size(data: str) -> int:
    """How large the file is, once it is clear that `data` holds one."""
    if data[:5].lower() == "data:":
        raise OdooRefused("Send the file as plain base64, without the 'data:...;base64,' prefix")
    size = 0
    if len(data) <= (MAX_FILE_BYTES + 2) // 3 * 4:
        try:
            size = len(base64.b64decode(data, validate=True))
        except (binascii.Error, ValueError) as exc:
            raise OdooRefused(f"'data' is not valid base64: {exc}") from None
        if not size:
            raise OdooRefused("The file is empty")
    if not 0 < size <= MAX_FILE_BYTES:
        raise OdooRefused(f"{_TOO_LARGE}, the most that can be uploaded. Attach it in Odoo itself")
    return size


# ---- reading -----------------------------------------------------------------


async def read_file(backend: Backend, attachment_id: int, *, only_shown: bool = False) -> File:
    """An attachment. With `only_shown`, the content is fetched only if its
    type is one that is shown."""
    await backend.check_access(ATTACHMENT, "read")
    check_record_id(attachment_id)
    await check_rows(backend, ATTACHMENT, [attachment_id])
    row = await _row(backend, attachment_id, ["name", "mimetype", "file_size", "type", "url"])
    mimetype = str(row.get("mimetype") or UNKNOWN_TYPE).partition(";")[0].strip().lower()
    size = _size(row)
    data, missing = None, None
    if row.get("type") == "url":
        missing = f"This attachment is a web link, not a file: {row.get('url') or 'no address'}"
    elif size is not None and size > MAX_FILE_BYTES:
        missing = f"{_TOO_LARGE}, the most that can be read here."
    elif not only_shown or _is_shown(mimetype):
        try:
            content = await _row(backend, attachment_id, ["datas"])
            data = await asyncio.to_thread(_decoded, content.get("datas"))
        except OdooAnswerTooLarge:
            missing = f"{_TOO_LARGE}, the most that can be read here."
    return File(
        f"odoo://attachment/{attachment_id}",
        str(row["name"]) if row.get("name") else None,
        mimetype,
        size,
        str(attachment_id),
        data,
        missing,
    )


async def read_field(backend: Backend, model: str, record_id: int, name: str) -> File:
    """The file in a binary field."""
    defs = await readable_fields(backend, model)
    if name not in defs:
        check_not_closed(model, defs, name)
        raise OdooRefused(f"Unknown field '{name}' on model '{model}'")
    if defs[name].get("type") != "binary":
        raise OdooRefused(f"Field '{name}' on '{model}' is not a binary field")
    check_record_id(record_id)
    await check_rows(backend, model, [record_id])
    uri, path = binary_uri(model, record_id, name), f"{model}/{record_id}/{name}"
    try:
        answer = await backend.call(model, "read", [[record_id], [name]], {}, write=False)
    except OdooAnswerTooLarge:
        missing = f"{_TOO_LARGE}, the most that can be read here."
        return File(uri, name, UNKNOWN_TYPE, None, path, None, missing)
    rows = rows_by_id(answer)
    if record_id not in rows:
        raise OdooRecordMissing(f"Record not found: {model} with ID {record_id}")
    data = await asyncio.to_thread(_decoded, rows[record_id].get(name))
    if not data:
        raise OdooRefused(f"Field '{name}' on {model}/{record_id} holds no data")
    return File(uri, name, _type_of(data), len(data), path, data)


async def _row(backend: Backend, attachment_id: int, names: list[str]) -> Mapping[str, Any]:
    answer = await backend.call(ATTACHMENT, "read", [[attachment_id], names], {}, write=False)
    rows = rows_by_id(answer)
    if attachment_id not in rows:
        raise OdooRecordMissing(f"Attachment not found: {attachment_id}")
    return rows[attachment_id]


def _size(row: Mapping[str, Any]) -> int | None:
    size = row.get("file_size")
    return size if isinstance(size, int) and not isinstance(size, bool) else None


def _decoded(value: Any) -> bytes:
    """A binary value as Odoo sends it: base64 text, `false` when empty."""
    if value is None or value is False:
        return b""
    if not isinstance(value, str | bytes):
        raise unexpected_answer()
    try:
        return base64.b64decode(value)
    except (binascii.Error, ValueError):
        pass
    raise unexpected_answer()


# ---- showing -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Shown:
    kind: str  # "text", "extracted_text", "image" or "link"
    text: str | None = field(default=None, repr=False)
    truncated: bool = False
    note: str | None = None


def is_text(mimetype: str) -> bool:
    return mimetype.startswith("text/") or mimetype in _TEXT_TYPES or mimetype.endswith("+xml")


def _is_shown(mimetype: str) -> bool:
    return is_text(mimetype) or mimetype in _IMAGES or mimetype == PDF


def _type_of(data: bytes) -> str:
    """A field does not say what kind of file it holds."""
    for mimetype, start in _IMAGES.items():
        if start.match(data):
            return mimetype
    if data.startswith(b"%PDF-"):
        return PDF
    try:
        text = data.decode()
    except UnicodeDecodeError:
        return UNKNOWN_TYPE
    if "\0" in text:
        return UNKNOWN_TYPE
    is_svg = re.match(r"\s*(?:<\?xml[^>]*>\s*)?<svg[\s>]", text)
    return "image/svg+xml" if is_svg else "text/plain"


def as_text(data: bytes) -> str | None:
    """None if it is no text after all."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


async def _shown(file: File) -> _Shown:
    if file.missing is not None:
        return _Shown("link", note=file.missing)
    as_link = _Shown("link", note=f"{file.mimetype} files are returned as a link.")
    if file.data is None:
        return as_link
    if not file.data:
        return _Shown("link", note="The file is empty.")
    if file.mimetype in _IMAGES:
        return _Shown("image") if _IMAGES[file.mimetype].match(file.data) else as_link
    if file.mimetype == PDF:
        return await _shown_pdf(file.data)
    text = await asyncio.to_thread(as_text, file.data)
    return as_link if text is None else _cut("text", text)


async def _shown_pdf(data: bytes) -> _Shown:
    found = await read_pdf(data, MAX_TEXT_CHARS + 1)
    if found is None or (not found.pages_read and found.stopped != "limit"):
        return _Shown(
            "link",
            note="No text could be taken from this PDF: it is damaged, protected by a password or "
            "takes too long to read. The download_url serves the file.",
        )
    if not found.text and found.pages_read == found.pages:
        return _Shown(
            "link", note="This PDF holds no text, it is probably a scan. Use the download_url."
        )
    if found.pages_read == found.pages or len(found.text) > MAX_TEXT_CHARS:
        cut = len(found.text) > MAX_TEXT_CHARS
        note = f"Only the first {MAX_TEXT_CHARS:,} characters are returned." if cut else None
        return _Shown("extracted_text", found.text[:MAX_TEXT_CHARS], cut, note)
    note = f"Only the text of the first {found.pages_read} of {found.pages} pages is returned."
    if found.stopped == "page":
        note += (
            f" Reading stopped at page {found.pages_read + 1}, which is damaged, too large or too "
            "slow to read."
        )
    elif found.stopped == "time":
        note += " Reading the others would have taken too long."
    note += " The download_url serves the whole file."
    return _Shown("extracted_text", found.text, True, note)


def _cut(kind: str, text: str) -> _Shown:
    if len(text) <= MAX_TEXT_CHARS:
        return _Shown(kind, text)
    note = (
        f"Only the first {MAX_TEXT_CHARS:,} of {len(text):,} characters are returned. The "
        "download_url serves the whole file."
    )
    return _Shown(kind, text[:MAX_TEXT_CHARS], True, note)


__all__ = ["list_record_attachments", "read_attachment", "upload_attachment"]
