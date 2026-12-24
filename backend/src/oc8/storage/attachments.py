"""Shared `FileAttachment` write path: S3 + text extraction, independent of
how the bytes arrived. `api/v1/files.py`'s upload endpoints and the agent
layer (`agent/control_tools.py`'s `write_output_file`, the run-output sync
in `runtime/executor.py`) both funnel through `store_attachment_bytes` so
neither has to duplicate the size cap, content-type allowlist, or the
extraction/truncation rules. The agent layer must not import the API layer,
so this lives in `storage`, not `api/v1/files.py`.

A chat file (`owner_type == "chat_message"`) whose extracted text is longer
than `INLINE_ATTACHMENT_CHARS` is marked `index_status = 'queued'` and its
FULL text is stored beside the file (`full_text_key`), for the background
ingest into the chat's own knowledge base (`oc8.chat.files_kb`, spec §5.4).
The row's `extracted_text` stays capped at `MAX_DOCUMENT_LENGTH`: it is what
the turn falls back to when indexing fails.

An audio file (`AUDIO_CONTENT_TYPES`) is taken for a chat file only: it is
stored with no text and `index_status = 'transcribing'`, and the background
job (`oc8.chat.audio_files`) sets it to `'done'` with the transcript as its
`extracted_text`, or to `'failed'` with a status note there instead
(`status_note`). Read a file's text through `attachment_text`, never
`extracted_text` itself: only it knows that a failed audio file's text is a
note about the file, not the file's words.
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import posixpath
import uuid
from functools import partial
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.knowledge.ingest import MAX_DOCUMENT_LENGTH, IngestionError, extract_text
from oc8.modelrouter.speech import AUDIO_TYPES
from oc8.storage import s3

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
#: A chat file up to this many extracted characters goes to the model whole;
#: a longer one is indexed in the chat's own knowledge base (spec §5.4).
INLINE_ATTACHMENT_CHARS = 20_000
#: The `index_status` values under which a chat file's full text is stored
#: beside it and the turn gets a note instead of the text.
INDEXED_STATUSES = ("queued", "indexed")
DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
#: Office documents by extension: `mimetypes` knows them only from the host's
#: mime tables, which a slim image does not have -- a deck an agent wrote
#: would otherwise be stored as `application/octet-stream` and skipped.
OFFICE_CONTENT_TYPES_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".docx": DOCX_CONTENT_TYPE,
    ".xlsx": XLSX_CONTENT_TYPE,
    ".pptx": PPTX_CONTENT_TYPE,
}
ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    DOCX_CONTENT_TYPE,
    XLSX_CONTENT_TYPE,
    PPTX_CONTENT_TYPE,
    "text/csv",
    "text/plain",
    "text/markdown",
    "text/html",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
}
#: Source, config and notebook files an agent writes are text a person reads
#: and downloads, never anything this side runs: each is stored as bytes and
#: served as a download (api/v1/files.py). Named by extension here rather than
#: through `mimetypes`, whose answers depend on the host's mime tables: `.ts`
#: comes back as an MPEG transport stream there, and `.go`, `.rs`, `.yaml`,
#: `.toml` and `.ipynb` as nothing. Executables and other binaries stay off
#: the allowlist and are skipped.
SOURCE_CONTENT_TYPES_BY_EXTENSION = {
    ".py": "text/x-python",
    ".sh": "application/x-sh",
    ".bash": "application/x-sh",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".jsx": "text/javascript",
    ".ts": "application/typescript",
    ".tsx": "application/typescript",
    ".c": "text/x-c",
    ".h": "text/x-c",
    ".cc": "text/x-c",
    ".cpp": "text/x-c",
    ".hpp": "text/x-c",
    ".java": "text/x-java",
    ".go": "text/x-go",
    ".rs": "text/x-rust",
    ".rb": "text/x-ruby",
    ".css": "text/css",
    ".json": "application/json",
    ".xml": "application/xml",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".toml": "application/toml",
    ".sql": "application/sql",
    ".ipynb": "application/x-ipynb+json",
}
#: The same files under the other names browsers and tools give them, so an
#: upload declaring one of these is accepted too.
SOURCE_CONTENT_TYPES = set(SOURCE_CONTENT_TYPES_BY_EXTENSION.values()) | {
    "text/x-shellscript",
    "application/javascript",
    "application/x-yaml",
    "text/yaml",
    "application/x-sql",
    "text/x-java-source",
}
ALLOWED_CONTENT_TYPES |= SOURCE_CONTENT_TYPES
IMAGE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
#: Audio a chat file may be: the types a transcription takes. Not in
#: `ALLOWED_CONTENT_TYPES`: only a chat upload is transcribed, so an agent's
#: instructions refuse audio and a run's audio output is skipped, as before.
AUDIO_CONTENT_TYPES = frozenset(AUDIO_TYPES)
#: Audio files by extension, for an upload whose type the browser left out.
AUDIO_CONTENT_TYPES_BY_EXTENSION = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/x-m4a",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".amr": "audio/amr",
    ".weba": "audio/webm",
    # A browser's own recordings (MediaRecorder). A declared video/* is still
    # refused; only a generic or missing type reaches this table.
    ".mp4": "audio/mp4",
    ".webm": "audio/webm",
}
#: Other names browsers and phones give these audio types, stored under the
#: canonical one the transcription takes.
AUDIO_CONTENT_TYPE_ALIASES = {
    "audio/opus": "audio/ogg",
    "audio/x-aac": "audio/aac",
    "audio/vnd.wave": "audio/wav",
}
#: What a browser sends when it does not know a file's type: the extension
#: decides then.
GENERIC_CONTENT_TYPES = frozenset({"", "application/octet-stream", "binary/octet-stream"})
#: An audio chat file's `index_status` while it is transcribed, and after.
TRANSCRIBING = "transcribing"
TRANSCRIBED = "done"
TRANSCRIPTION_FAILED = "failed"
#: What a failed audio file's `extracted_text` starts with: `[oc8-status:<code>]
#: <sentence>`. The status decides what the text is (`attachment_text`); the
#: prefix only keeps a note recognisable wherever it is seen raw.
STATUS_NOTE_PREFIX = "[oc8-status:"
#: Why an audio file has no transcript: (code, sentence). The code lets the
#: chip say it in the person's language; the sentence is the fallback and what
#: the turn's system note says. Fixed: nothing from the provider is passed on.
NO_SPEECH = ("no_speech", "No speech was recognised in this file.")
NO_MODEL = ("no_model", "No speech model is set up, so audio files can't be transcribed.")
UNAVAILABLE = ("unavailable", "Transcription isn't available right now.")
QUOTA = (
    "quota",
    "This file is longer than the transcription minutes left for today; they renew at midnight.",
)
IN_PROGRESS = (
    "in_progress",
    "Another transcription of yours was still running. Upload the file again.",
)
TOO_LARGE = ("too_large", "This file is too large to transcribe.")
NOT_AUDIO = ("not_audio", "This file isn't in an audio format that can be transcribed.")
FAILED = ("failed", "Transcribing this file failed.")
NOT_QUEUED = ("not_queued", "This file couldn't be queued for transcription.")
SECRET = ("secret", "This recording contains a secret, so its transcript was not kept.")
_BINARY_EXTRACT_TYPES = {
    "application/pdf",
    DOCX_CONTENT_TYPE,
    XLSX_CONTENT_TYPE,
    PPTX_CONTENT_TYPE,
}


def content_type_for(filename: str) -> str:
    """The content type a file is stored under, from its name alone."""
    ext = posixpath.splitext(filename)[1].lower()
    known = SOURCE_CONTENT_TYPES_BY_EXTENSION.get(ext) or OFFICE_CONTENT_TYPES_BY_EXTENSION.get(ext)
    if known is not None:
        return known
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def upload_content_type(content_type: str | None, filename: str) -> str:
    """The type an upload is stored under: an office or audio file whose type
    the browser left out or made generic is known by its extension, and an
    audio type's other names become the canonical one."""
    declared = (content_type or "").split(";", 1)[0].strip().lower()
    if declared in GENERIC_CONTENT_TYPES:
        ext = posixpath.splitext(filename)[1].lower()
        return OFFICE_CONTENT_TYPES_BY_EXTENSION.get(
            ext, AUDIO_CONTENT_TYPES_BY_EXTENSION.get(ext, "application/octet-stream")
        )
    return AUDIO_CONTENT_TYPE_ALIASES.get(declared, content_type or declared)


def is_audio(row: m.FileAttachment) -> bool:
    """A transcribed (or to-be-transcribed) audio chat file."""
    return row.content_type in AUDIO_CONTENT_TYPES


def status_note(code: str, sentence: str) -> str:
    """The `extracted_text` of an audio file that could not be transcribed."""
    return f"{STATUS_NOTE_PREFIX}{code}] {sentence}"


def transcription_state(row: m.FileAttachment) -> tuple[str | None, str | None, str | None]:
    """(status, note code, note) of an audio chat file; all None for any
    other file. The note only when transcription failed."""
    if not is_audio(row) or row.index_status is None:
        return None, None, None
    if row.index_status != TRANSCRIPTION_FAILED:
        return row.index_status, None, None
    raw = row.extracted_text or ""
    if raw.startswith(STATUS_NOTE_PREFIX) and "] " in raw:
        code, _, sentence = raw[len(STATUS_NOTE_PREFIX) :].partition("] ")
        return row.index_status, code, sentence
    return row.index_status, "failed", raw or None


def attachment_text(row: m.FileAttachment) -> str | None:
    """What a file says: its extracted text -- for an audio file only its
    finished transcript. A failed audio file's status note and a still
    transcribing one's nothing are never the file's words."""
    if is_audio(row) and row.index_status is not None and row.index_status != TRANSCRIBED:
        return None
    return row.extracted_text


def full_text_key(row: m.FileAttachment) -> str:
    """Where a large chat file's full extracted text is stored, beside it."""
    return f"{row.bucket_key}.text"


def _chat_file_status(extracted_text: str | None) -> str | None:
    if extracted_text is None:
        return None
    if len(extracted_text) <= INLINE_ATTACHMENT_CHARS:
        return "inline"
    if len(extracted_text) > get_settings().chat_file_max_chars:
        # Above the chat-file ceiling: never indexed, handed over truncated.
        return "failed"
    return "queued"


async def delete_attachment_blobs(row: m.FileAttachment) -> None:
    """Delete what a row owns in the object store: the file, and the full text
    stored beside a large chat file."""
    await s3.delete_object(row.bucket_key)
    if row.index_status is not None and row.index_status != "inline" and not is_audio(row):
        await s3.delete_object(full_text_key(row))


class AttachmentRejected(Exception):
    """Base for the two rejection reasons callers must distinguish (413 vs 422
    at the API layer; a plain tool error for the agent layer)."""


class UnsupportedContentType(AttachmentRejected):
    pass


class AttachmentTooLarge(AttachmentRejected):
    pass


async def store_attachment_bytes(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    owner_type: str,
    owner_id: uuid.UUID,
    filename: str,
    raw: bytes,
    content_type: str,
    data_rights: dict[str, Any] | None = None,
) -> m.FileAttachment:
    audio = content_type in AUDIO_CONTENT_TYPES
    if audio and owner_type != "chat_message":
        raise UnsupportedContentType("audio files can only be attached to a chat message")
    if content_type not in ALLOWED_CONTENT_TYPES and not audio:
        raise UnsupportedContentType(f"unsupported content type: {content_type!r}")
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise AttachmentTooLarge("file exceeds 25 MB limit")

    is_image = content_type in IMAGE_CONTENT_TYPES
    extracted_text: str | None = None
    full_text: str | None = None
    if not is_image and not audio:
        payload = (
            base64.b64encode(raw).decode()
            if content_type in _BINARY_EXTRACT_TYPES
            else raw.decode("utf-8", errors="replace")
        )
        try:
            # Source files are plain text to read back, whatever their type.
            # Parsing a PDF or a spreadsheet blocks for as long as it takes:
            # off the event loop, so other runs and requests keep moving.
            extracted_text = await asyncio.to_thread(
                partial(
                    extract_text,
                    content=payload,
                    content_type=(
                        "text/plain" if content_type in SOURCE_CONTENT_TYPES else content_type
                    ),
                )
            )
        except IngestionError:
            extracted_text = None  # storage still succeeds -- see files.py's Global Constraints
        full_text = extracted_text
        if extracted_text is not None and len(extracted_text) > MAX_DOCUMENT_LENGTH:
            # Truncate, never refuse -- the same 200,000-char cap the
            # knowledge-base ingest path uses, applied here because
            # `extract_text` itself does not enforce it (its KB caller does,
            # by failing the job -- not an option here, where an
            # oversized-but-readable file must still store successfully).
            # Without this, a 25 MB spreadsheet's whole extracted text is
            # appended verbatim to a run's task text and sent to the model:
            # nothing downstream bounds it, since `trim_to_budget` always
            # keeps the newest message even when it alone blows the budget.
            extracted_text = extracted_text[:MAX_DOCUMENT_LENGTH]

    if audio:
        # Transcribed in the background (`oc8.chat.audio_files`).
        index_status: str | None = TRANSCRIBING
    elif owner_type == "chat_message":
        index_status = _chat_file_status(full_text)
    else:
        index_status = None
    bucket_key = f"{tenant_id}/{owner_type}/{uuid.uuid4()}-{filename}"
    await s3.put_object(bucket_key, raw, content_type)

    row = m.FileAttachment(
        tenant_id=tenant_id,
        owner_type=owner_type,
        owner_id=owner_id,
        bucket_key=bucket_key,
        filename=filename,
        content_type=content_type,
        size_bytes=len(raw),
        extracted_text=extracted_text,
        is_image=is_image,
        index_status=index_status,
        data_rights=data_rights,
    )
    if index_status == "queued" and full_text is not None:
        await s3.put_object(full_text_key(row), full_text.encode(), "text/plain; charset=utf-8")
    db.add(row)
    await db.flush()
    return row


async def _lock_root(db: AsyncSession, root_id: uuid.UUID) -> m.FileAttachment | None:
    """The original file's row, locked and read afresh."""
    return (
        await db.execute(
            select(m.FileAttachment)
            .where(m.FileAttachment.id == root_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def copy_attachment(
    db: AsyncSession, row: m.FileAttachment, *, owner_id: uuid.UUID
) -> m.FileAttachment:
    """A copy of `row`, file included, for another owner of the same type --
    an edited chat turn gets its own copy of the original turn's files, so
    each row keeps owning (and on deletion removing) exactly one stored blob.

    A large chat file's copy is not ingested again: it shares the index of the
    file it was copied from (`indexed_from_id`, the original) and takes its
    status. To read that status reliably the original's row is locked first:
    the ingest worker sets the status of the original and of every copy naming
    it under the same lock (`chat.files_kb.finish_chat_file`), so a copy made
    while the original is still queued is either seen by it or sees its result.
    Its full text is copied too, so the copy stays readable page by page.

    An audio file still being transcribed is shared the same way: the copy
    names the original (`indexed_from_id`) and the transcription job sets its
    result on both (`chat.audio_files.finish_transcription`, under the same
    lock); a finished one's copy takes its transcript or note."""
    index_status = row.index_status
    extracted_text = row.extracted_text
    indexed_from_id: uuid.UUID | None = None
    if index_status == TRANSCRIBING:
        indexed_from_id = row.indexed_from_id or row.id
        root = await _lock_root(db, indexed_from_id)
        if root is None:
            # The original went before its transcript came: nothing will set it.
            index_status = TRANSCRIPTION_FAILED
            extracted_text = status_note(*FAILED)
        elif root.index_status != TRANSCRIBING:
            index_status, extracted_text = root.index_status, root.extracted_text
    elif index_status in INDEXED_STATUSES:
        indexed_from_id = row.indexed_from_id or row.id
        root = await _lock_root(db, indexed_from_id)
        if root is None:
            # The original is gone: nothing marks a copy of a queued file any
            # more, and the index of an indexed one goes with the last file
            # sharing it (`chat.files_kb.forget_chat_file`), which this copy
            # cannot count on. Handed over inline.
            index_status = "failed"
        elif root.index_status is not None:
            index_status = root.index_status
    bucket_key = f"{row.tenant_id}/{row.owner_type}/{uuid.uuid4()}-{row.filename}"
    await s3.put_object(bucket_key, await s3.get_object(row.bucket_key), row.content_type)
    copy = m.FileAttachment(
        tenant_id=row.tenant_id,
        owner_type=row.owner_type,
        owner_id=owner_id,
        bucket_key=bucket_key,
        filename=row.filename,
        content_type=row.content_type,
        size_bytes=row.size_bytes,
        extracted_text=extracted_text,
        is_image=row.is_image,
        index_status=index_status,
        indexed_from_id=(
            indexed_from_id if index_status in (*INDEXED_STATUSES, TRANSCRIBING) else None
        ),
    )
    if copy.index_status in INDEXED_STATUSES:
        try:
            full_text = await s3.get_object(full_text_key(row))
        except s3.ObjectNotFound:
            # Nothing to read page by page: the copy is handed over inline.
            copy.index_status, copy.indexed_from_id = "failed", None
        else:
            await s3.put_object(full_text_key(copy), full_text, "text/plain; charset=utf-8")
    db.add(copy)
    await db.flush()
    return copy
