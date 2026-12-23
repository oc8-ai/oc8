"""Board lifecycle: archive and restore with the department, and delete a board.

Archiving a department archives its boards (`deleted_at`, the same `now`), and
restoring clears only those that were not deleted on their own (`removed_at IS
NULL`). Deleting a board removes its append-only history on purpose: the app role
keeps DELETE (not UPDATE) on those tables for exactly this.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, select, update

from oc8 import models as m
from oc8.data_rights.results import board_rows_seen_by

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession


async def archive_department_boards(
    db: AsyncSession, *, department_id: uuid.UUID, now: dt.datetime
) -> int:
    """Archive the department's live boards; returns how many."""
    result = await db.execute(
        update(m.DataBoard)
        .where(m.DataBoard.department_id == department_id, m.DataBoard.deleted_at.is_(None))
        .values(deleted_at=now)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def restore_department_boards(db: AsyncSession, *, department_id: uuid.UUID) -> int:
    """Bring back the department's archived boards, except those a person removed."""
    result = await db.execute(
        update(m.DataBoard)
        .where(
            m.DataBoard.department_id == department_id,
            m.DataBoard.deleted_at.is_not(None),
            m.DataBoard.removed_at.is_(None),
        )
        .values(deleted_at=None)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def lock_live_board(
    db: AsyncSession, board_id: uuid.UUID, *, archived: bool = True
) -> m.DataBoard | None:
    """Re-select a board `FOR UPDATE` where it is not removed, or `None`.

    `board_write` takes the same lock, so a delete that holds it serializes against
    concurrent writers: the count the person confirmed cannot move, and a later
    writer sees the board removed. Call it before counting.

    `archived=False` also answers `None` for a board archived with its department
    (the delete route: an archive racing it must not let it delete the board).
    The other callers read `deleted_at` themselves and keep the default.
    """
    conditions = [m.DataBoard.id == board_id, m.DataBoard.removed_at.is_(None)]
    if not archived:
        conditions.append(m.DataBoard.deleted_at.is_(None))
    stmt = (
        select(m.DataBoard)
        .where(*conditions)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def count_board_records(
    db: AsyncSession, board_id: uuid.UUID, *, member_id: uuid.UUID
) -> int:
    """How many records of the board the member sees right now (what a delete
    confirms)."""
    seen = await board_rows_seen_by(db, m.DataBoardBatch.board_id == board_id, member_id=member_id)
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(m.DataBoardRecord)
                .join(m.DataBoardBatch, m.DataBoardBatch.id == m.DataBoardRecord.batch_id)
                .where(m.DataBoardRecord.board_id == board_id, seen)
            )
        ).scalar_one()
    )


async def remove_board(db: AsyncSession, board: m.DataBoard, *, now: dt.datetime) -> int:
    """Delete the board's records, batches and spec versions and mark it removed.

    The row stays (removed_at) so a stale link answers "removed". Returns the
    number of records deleted. Refuses a board that is already removed.
    """
    if board.removed_at is not None:
        raise ValueError("board_already_removed")
    deleted = await db.execute(
        delete(m.DataBoardRecord).where(m.DataBoardRecord.board_id == board.id)
    )
    await db.execute(delete(m.DataBoardBatch).where(m.DataBoardBatch.board_id == board.id))
    await db.execute(
        delete(m.DataBoardSpecVersion).where(m.DataBoardSpecVersion.board_id == board.id)
    )
    board.removed_at = now
    await db.flush()
    return int(deleted.rowcount or 0)  # type: ignore[attr-defined]
