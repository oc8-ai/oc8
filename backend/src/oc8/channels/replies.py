"""What of a run may be said on a messenger, and what is said in its place.

An answer, a question or a failure quotes what the run read, so it is as sensitive as
that: the least a channel has to be cleared for (`max_classification`) follows from it.
"""

from __future__ import annotations

import logging
import uuid
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.data_rights.touched import (
    CONFIDENTIAL_KNOWLEDGE,
    RESTRICTED_KNOWLEDGE,
    of_systems,
    run_entries,
)
from oc8.db.savepoints import contained
from oc8.ids import uuid_or_none

logger = logging.getLogger(__name__)

#: What nothing that quotes a run may be below: the class of whatever says nothing else.
USUAL: Final = "internal"
#: Data somebody's right decides on, theirs too, and confidential knowledge.
_BY_RIGHT: Final = "confidential"
#: Never on a messenger, whatever it is cleared for (`dispatch.may_carry`).
_NEVER_LEAVES: Final = "restricted"


async def classification_of(db: AsyncSession, run: m.AgentRun) -> str:
    """How sensitive what `run` says is, by what it read and was told: the earlier
    answers in its chat and those of the work it handed on are on it too
    (`data_rights.touched`). `restricted` also when that cannot be found out."""
    if (run.context or {}).get("contains_restricted"):
        return _NEVER_LEAVES
    try:
        async with contained(db):
            entries = await run_entries(db, [run.id])
    except Exception:
        logger.warning("run %s: could not tell what it read", run.id, exc_info=True)
        return _NEVER_LEAVES
    if RESTRICTED_KNOWLEDGE in entries:
        return _NEVER_LEAVES
    if CONFIDENTIAL_KNOWLEDGE in entries or of_systems(entries):
        return _BY_RIGHT
    return USUAL


def withheld(run: m.AgentRun, *, question: bool = False) -> str:
    """Said in place of what a channel may not carry: that there is something, and where."""
    what = "a question" if question else "a reply"
    base = get_settings().frontend_base_url.rstrip("/")
    session_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    path = f"/oscar?session={session_id}" if session_id is not None else "/oscar"
    return f"I have {what} for you that this channel may not show. Open the chat: {base}{path}"


async def member_of_chat(db: AsyncSession, run: m.AgentRun) -> uuid.UUID | None:
    """Whose chat `run` answers in: only they are told on a messenger."""
    session_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    if session_id is None:
        return None
    member_id: uuid.UUID | None = await db.scalar(
        select(m.ChatSession.member_id).where(
            m.ChatSession.id == session_id, m.ChatSession.tenant_id == run.tenant_id
        )
    )
    return member_id
