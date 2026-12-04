"""The file on the card of a held call, and its preview.

A held call that takes a file (an `x-oc8-file` argument) names it by its
attachment id: the shell or `pin_file_arguments` pinned it before the call
was decided. Its card carries:

- `payload.file`: `{file_id, name, size, mime_type, target}`, read at hold
  time under the run's own file rules (`RunFiles.find_by_id`); `target` is
  where it goes, from the call's other arguments, in neutral words;
- `payload.previews`: the ids of page images oc8 rendered from those bytes
  (`oc8.previews.render`), with `payload.preview_note` saying why there are
  none. Both are missing while the render is still running.

The render starts once the card is committed, in the background
(`schedule_previews`): the card never waits for it. Its result is written
only onto a card that is still pending, as a merge of those keys -- a card
decided meanwhile is left exactly as it was decided.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import bindparam, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.previews.render import RENDERABLE, render_previews, unavailable_reason
from oc8.runtime.fencing import one_line

if TYPE_CHECKING:
    # `oc8.agent` imports this module (its engine raises held calls).
    from oc8.agent.run_files import FilePath, RunFiles

logger = logging.getLogger(__name__)

#: How much of the call's other arguments the target shows.
_TARGET_CHARS = 300
_TARGET_VALUE_CHARS = 120


def target_of(arguments: Mapping[str, Any], paths: list[FilePath]) -> str:
    """Where a file goes, from the call's arguments other than its files:
    each plain value as `name: value`, in the order given. Neutral -- it
    names no system, it repeats what the call says."""
    file_keys = {path[0] for path in paths if path and isinstance(path[0], str)}
    parts: list[str] = []
    for key, value in arguments.items():
        if key in file_keys or isinstance(value, bool) or value is None or value == "":
            continue
        if not isinstance(value, str | int | float):
            continue
        parts.append(f"{one_line(str(key), 40)}: {one_line(str(value), _TARGET_VALUE_CHARS)}")
    return one_line(" · ".join(parts), _TARGET_CHARS)


async def held_file_terms(
    db: AsyncSession,
    *,
    files: RunFiles | None,
    arguments: Mapping[str, Any],
    paths: list[FilePath],
) -> dict[str, Any]:
    """The payload keys for the card of a held call that takes a file:
    `file`, and -- when no preview is coming -- `previews: []` with its
    `preview_note`. Empty when the call names no file this run may use."""
    from oc8.agent.run_files import file_references

    if not paths or files is None:
        return {}
    row: m.FileAttachment | None = None
    for ref in file_references(arguments, paths):
        row = await files.find_by_id(db, ref)
        if row is not None:
            break
    if row is None:
        return {}
    terms: dict[str, Any] = {
        "file": {
            "file_id": str(row.id),
            "name": row.filename,
            "size": row.size_bytes,
            "mime_type": row.content_type,
            "target": target_of(arguments, paths),
        }
    }
    note = unavailable_reason()
    if note is None and row.content_type not in RENDERABLE:
        note = "There is no preview for this type of file."
    if note is not None:
        terms.update(previews=[], preview_note=note)
    return terms


def file_line(payload: Mapping[str, Any]) -> str:
    """The card's file as one line of text, for a messenger: name, size,
    target. Empty when the card carries no file."""
    info = payload.get("file")
    if not isinstance(info, Mapping) or not info.get("name"):
        return ""
    size = info.get("size")
    line = f"File: {one_line(str(info['name']), 120)}"
    if isinstance(size, int) and not isinstance(size, bool):
        line += f" ({_size(size)})"
    target = info.get("target")
    if isinstance(target, str) and target:
        line += f" → {one_line(target, _TARGET_CHARS)}"
    return line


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
    """Render the preview of the card's file once the card is committed, in
    the background. Nothing for a card without a file, or one whose file
    gets no preview (`previews` already set)."""
    payload = approval.payload or {}
    info = payload.get("file")
    if approval.action_type != "tool_send" or not isinstance(info, Mapping):
        return
    if "previews" in payload:
        return
    try:
        file_id = uuid.UUID(str(info.get("file_id")))
        run_id = uuid.UUID(str(payload.get("run_id"))) if payload.get("run_id") else None
    except ValueError:
        return
    tenant_id, approval_id = approval.tenant_id, approval.id

    async def _job() -> None:
        await fill_previews(
            tenant_id=tenant_id, approval_id=approval_id, file_id=file_id, run_id=run_id
        )

    async def _start() -> None:
        _spawn(_job)

    from oc8.realtime.emit import publish_after_commit

    publish_after_commit(db, _start)


async def fill_previews(
    *,
    tenant_id: uuid.UUID,
    approval_id: uuid.UUID,
    file_id: uuid.UUID,
    run_id: uuid.UUID | None,
) -> None:
    """Render, then write `previews` (and `preview_note`) onto the card while
    it is still pending, and tell the people who see it. Never raises."""
    from oc8.approvals.service import publish_updated
    from oc8.db.session import tenant_session

    try:
        async with tenant_session(tenant_id) as db:
            result = await render_previews(
                db, tenant_id=tenant_id, attachment_id=file_id, run_id=run_id
            )
            merge: dict[str, Any] = {"previews": [str(p) for p in result.previews]}
            if result.note is not None:
                merge["preview_note"] = result.note
            # One statement, on a pending card only: a decision taken while
            # the render ran holds the row lock first, and this then finds
            # the card decided and writes nothing.
            written = (
                await db.execute(
                    update(m.ApprovalRequest)
                    .where(
                        m.ApprovalRequest.id == approval_id,
                        m.ApprovalRequest.tenant_id == tenant_id,
                        m.ApprovalRequest.status == "pending",
                    )
                    .values(
                        payload=m.ApprovalRequest.payload.op("||")(
                            bindparam("preview_merge", merge, type_=JSONB)
                        )
                    )
                    .returning(m.ApprovalRequest.id)
                    .execution_options(synchronize_session=False)
                )
            ).scalar_one_or_none()
            if written is None:
                return
            approval = await db.get(m.ApprovalRequest, approval_id, populate_existing=True)
            if approval is not None:
                await publish_updated(db, approval, after_commit=True)
    except Exception:
        logger.warning("preview for approval %s failed", approval_id, exc_info=True)
