"""The files on the card of a held call, and their previews.

A held call that takes files (`x-oc8-file` arguments) names each by its
attachment id: the shell or `pin_file_arguments` pinned them before the call
was decided. Its card carries:

- `payload.files`: EVERY reference at the call's file arguments, in order.
  One that resolves to a file this run may use (`RunFiles.find_by_id`, the
  rule the call resolves it under) is `{file_id, name, size, mime_type,
  resolved: true}`; any other is `{reference, resolved: false}` -- shown as
  "not resolved", never left out. A call naming one is normally refused
  before it is held (`run_files.refuse_unresolved_files`); this stays for a
  file gone between the check and the card.
- `payload.file_target`: where they go, from the call's other arguments.
- Previews: the first `MAX_PREVIEW_FILES` renderable files are rendered;
  every other resolved file says why it has none in its own entry
  (`previews: []`, `preview_note`). The render's results arrive later as
  `payload.previews` / `payload.preview_notes`, maps keyed by file id.

The render starts once the card is committed, in the background
(`schedule_previews`), and never holds a database session while the sandbox
runs. Its pages are stored, and the maps merged, only while the card is still
pending (`approvals.repo.pending_card_locked`, `merge_pending_payload`) -- a
card decided meanwhile stays exactly as it was decided, with no orphan pages.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import unicodedata
import uuid
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.previews.render import (
    NO_PREVIEW_FOR_TYPE,
    RENDERABLE,
    load_source,
    render_source,
    store_pages,
    unavailable_reason,
)
from oc8.runtime.fencing import one_line

if TYPE_CHECKING:
    # `oc8.agent` imports this module (its engine raises held calls).
    from oc8.agent.run_files import FilePath, RunFiles

logger = logging.getLogger(__name__)

#: How many files of one card get a preview.
MAX_PREVIEW_FILES = 3
#: How much of the call's other arguments the target shows.
_TARGET_CHARS = 300
#: A text value longer than this is free text (a message, a description),
#: not a place: it is left out of the target rather than cut.
_TARGET_VALUE_CHARS = 120
_NAME_CHARS = 200
#: Past the render's timeout plus this, a card whose previews never arrived
#: says so (a restart or a lost task ended the render).
_LATE_SLACK_S = 120
NOT_FINISHED = "The preview was not finished."
COULD_NOT_READ = "The file could not be read."
COULD_NOT_STORE = "The preview could not be stored."
#: Invisible and reordering characters (bidi overrides, zero-width joiners),
#: and anything else that is not text a person reads.
_HIDDEN_CATEGORIES = frozenset({"Cf", "Cc", "Co", "Cs", "Cn", "Zl", "Zp"})


def plain(text: str, limit: int) -> str:
    """`text` as one line a person can trust: no invisible or bidi
    characters, at most `limit` characters."""
    shown = "".join(
        " " if unicodedata.category(ch) in _HIDDEN_CATEGORIES else ch for ch in str(text)
    )
    return one_line(shown, limit)


def target_of(arguments: Mapping[str, Any], paths: list[FilePath]) -> str:
    """Where the files go, from the call's arguments other than its files:
    each short plain value as `name: value`, in the order given. Neutral --
    it names no system, it repeats what the call says. Free text (a value
    over 120 characters) is left out, not cut."""
    file_keys = {path[0] for path in paths if path and isinstance(path[0], str)}
    parts: list[str] = []
    for key, value in arguments.items():
        if key in file_keys or isinstance(value, bool) or value is None or value == "":
            continue
        if not isinstance(value, str | int | float):
            continue
        text = str(value)
        if len(text) > _TARGET_VALUE_CHARS:
            continue
        shown = plain(text, _TARGET_VALUE_CHARS)
        if shown:
            parts.append(f"{plain(str(key), 40)}: {shown}")
    return one_line(" · ".join(parts), _TARGET_CHARS)


def _reference_text(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return plain(text, _NAME_CHARS) or "—"


async def held_file_terms(
    db: AsyncSession,
    *,
    files: RunFiles | None,
    arguments: Mapping[str, Any],
    paths: list[FilePath],
) -> dict[str, Any]:
    """The payload keys for the card of a held call that takes files:
    `files` (every reference, resolved or not) and `file_target`. Empty when
    the call names no file at all."""
    from oc8.agent.run_files import file_references

    if not paths:
        return {}
    references = file_references(arguments, paths)
    if not references:
        return {}
    note = unavailable_reason()
    entries: list[dict[str, Any]] = []
    seen: set[uuid.UUID] = set()
    rendered = 0
    for value in references:
        row = (
            await files.find_by_id(db, value)
            if files is not None and isinstance(value, str)
            else None
        )
        if row is None:
            entries.append({"reference": _reference_text(value), "resolved": False})
            continue
        if row.id in seen:
            continue
        seen.add(row.id)
        entry: dict[str, Any] = {
            "file_id": str(row.id),
            "name": (name := plain(row.filename, _NAME_CHARS)),
            # As it is, where that differs: a messenger shows the whole of it.
            **({"filename": row.filename} if name != row.filename else {}),
            "size": row.size_bytes,
            "mime_type": row.content_type,
            "resolved": True,
        }
        why = note
        if why is None and row.content_type not in RENDERABLE:
            why = NO_PREVIEW_FOR_TYPE
        if why is None and rendered >= MAX_PREVIEW_FILES:
            why = f"Only the first {MAX_PREVIEW_FILES} files get a preview."
        if why is None:
            rendered += 1
        else:
            entry.update(previews=[], preview_note=why)
        entries.append(entry)
    return {"files": entries, "file_target": target_of(arguments, paths)}


def to_render(payload: Mapping[str, Any]) -> list[uuid.UUID]:
    """The files of the card whose previews are still to come."""
    out: list[uuid.UUID] = []
    entries = payload.get("files")
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping) or not entry.get("resolved") or "previews" in entry:
            continue
        try:
            out.append(uuid.UUID(str(entry.get("file_id"))))
        except ValueError:
            continue
    return out


def file_previews(
    payload: Mapping[str, Any], entry: Mapping[str, Any], *, created_at: dt.datetime | None
) -> tuple[list[str] | None, str | None]:
    """`(previews, note)` of one file of a card: its pages, none with the
    reason, or `(None, None)` while the render may still be running. A card
    older than the render's timeout plus some slack whose previews never
    arrived says so rather than waiting for ever."""
    if not entry.get("resolved"):
        return [], None
    own = entry.get("previews")
    if isinstance(own, list):
        note = entry.get("preview_note")
        return [str(p) for p in own if isinstance(p, str)], (
            note if isinstance(note, str) else None
        )
    file_id = str(entry.get("file_id") or "")
    found = payload.get("previews")
    notes = payload.get("preview_notes")
    if isinstance(found, Mapping):
        pages = found.get(file_id)
        note = notes.get(file_id) if isinstance(notes, Mapping) else None
        return (
            [str(p) for p in pages if isinstance(p, str)] if isinstance(pages, list) else [],
            note if isinstance(note, str) else None,
        )
    late = dt.timedelta(seconds=get_settings().preview_render_timeout_s + _LATE_SLACK_S)
    if created_at is not None and dt.datetime.now(tz=dt.UTC) - created_at > late:
        return [], NOT_FINISHED
    return None, None


def listed_file_ids(payload: Mapping[str, Any]) -> set[str]:
    """Exactly the files a card shows whoever decides it: those the call
    resolved to, and the page images of them."""
    out: set[str] = set()
    entries = payload.get("files")
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, Mapping) and entry.get("resolved") and entry.get("file_id"):
            out.add(str(entry["file_id"]))
            out.update(file_previews(payload, entry, created_at=None)[0] or [])
    return out


def held_files(payload: Mapping[str, Any]) -> tuple[list[tuple[str, str]], bool]:
    """The card's files for a messenger, each with a label: its name in full and its size (or
    the reference that did not resolve). And whether that is all there is to know of them:
    where they go is in the call's arguments, which a messenger shows in full."""
    entries = payload.get("files") or []
    listed = [e for e in entries if isinstance(e, Mapping)] if isinstance(entries, list) else []
    lines: list[tuple[str, str]] = []
    whole = len(listed) == len(entries)
    for number, entry in enumerate(listed, 1):
        label = "File" if len(listed) == 1 else f"File {number}"
        if not entry.get("resolved"):
            whole = False
            lines.append((label, f"not resolved: {entry.get('reference') or ''}"))
            continue
        name = str(entry.get("filename") or entry.get("name") or "")
        # A card from before the whole name was kept may have a cut one.
        whole = whole and bool(name) and ("filename" in entry or len(name) < _NAME_CHARS)
        size = entry.get("size")
        if isinstance(size, int) and not isinstance(size, bool):
            name = f"{name} ({_size(size)})"
        lines.append((label, name))
    return lines, whole


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _spawn_task(job: Callable[[], Coroutine[Any, Any, None]]) -> None:
    task = asyncio.get_running_loop().create_task(job())
    _jobs.add(task)
    task.add_done_callback(_jobs.discard)


#: Live references to running renders: an unreferenced task can be
#: garbage-collected mid-flight.
_jobs: set[asyncio.Task[None]] = set()
#: How a render job is started. Swapped out in tests, where nothing runs in
#: the background unless a test runs it.
_spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], None] = _spawn_task


def schedule_previews(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """Render the previews of the card's files once the card is committed,
    in the background. Nothing for a card with no file to render."""
    payload = approval.payload or {}
    if approval.action_type != "tool_send":
        return
    file_ids = to_render(payload)
    if not file_ids:
        return
    try:
        run_id = uuid.UUID(str(payload.get("run_id"))) if payload.get("run_id") else None
    except ValueError:
        return
    tenant_id, approval_id = approval.tenant_id, approval.id

    async def _job() -> None:
        await fill_previews(
            tenant_id=tenant_id, approval_id=approval_id, file_ids=file_ids, run_id=run_id
        )

    async def _start() -> None:
        _spawn(_job)

    from oc8.realtime.emit import publish_after_commit

    publish_after_commit(db, _start)


async def fill_previews(
    *,
    tenant_id: uuid.UUID,
    approval_id: uuid.UUID,
    file_ids: list[uuid.UUID],
    run_id: uuid.UUID | None,
) -> None:
    """Render each file, then -- while the card is still pending -- keep the
    pages and write `previews` / `preview_notes` onto it, and tell the people
    who see it. No session is open while a sandbox runs. Never raises; a
    file that cannot be read or whose pages cannot be stored gets no pages
    and a note, and the other files keep theirs."""
    from oc8.approvals.repo import merge_pending_payload, pending_card_locked
    from oc8.approvals.service import publish_updated
    from oc8.db.session import tenant_session

    try:
        rendered: dict[uuid.UUID, tuple[uuid.UUID, list[bytes]]] = {}
        notes: dict[str, str] = {}
        for file_id in file_ids:
            try:
                async with tenant_session(tenant_id) as db:
                    source = await load_source(
                        db, tenant_id=tenant_id, attachment_id=file_id, run_id=run_id
                    )
            except Exception:
                logger.warning("preview of file %s: reading it failed", file_id, exc_info=True)
                notes[str(file_id)] = COULD_NOT_READ
                continue
            if isinstance(source, str):
                notes[str(file_id)] = source
                continue
            images = await render_source(source, tenant_id=tenant_id, attachment_id=file_id)
            if isinstance(images, str):
                notes[str(file_id)] = images
                continue
            rendered[file_id] = (source.owner, images)
        async with tenant_session(tenant_id) as db:
            # Decided while rendering: nothing is kept, nothing written.
            if not await pending_card_locked(db, tenant_id=tenant_id, approval_id=approval_id):
                return
            previews: dict[str, list[str]] = {str(f): [] for f in file_ids}
            for file_id, (owner, images) in rendered.items():
                try:
                    # One file's pages, all or none: a failed store leaves
                    # no half of them behind, and the others stand.
                    async with db.begin_nested():
                        kept = await store_pages(
                            db, tenant_id=tenant_id, owner=owner, images=images
                        )
                except Exception:
                    logger.warning(
                        "preview of file %s: storing a page failed", file_id, exc_info=True
                    )
                    notes[str(file_id)] = COULD_NOT_STORE
                    continue
                previews[str(file_id)] = [str(p) for p in kept]
            approval = await merge_pending_payload(
                db,
                tenant_id=tenant_id,
                approval_id=approval_id,
                merge={"previews": previews, "preview_notes": notes},
            )
            if approval is not None:
                await publish_updated(db, approval, after_commit=True)
    except Exception:
        logger.warning("preview for approval %s failed", approval_id, exc_info=True)
