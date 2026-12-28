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
from oc8.data_rights.touched import entries_of, of_systems
from oc8.db.savepoints import contained
from oc8.ids import uuid_or_none
from oc8.knowledge.retrieval import may_quote_confidential

logger = logging.getLogger(__name__)

#: What nothing that quotes a run may be below: the class of whatever says nothing else.
USUAL: Final = "internal"
#: Data somebody's right decides on, theirs too: not everybody here may read it.
_BY_RIGHT: Final = "confidential"
#: Never on a messenger, whatever it is cleared for (`dispatch.may_carry`).
_NEVER_LEAVES: Final = "restricted"


async def classification_of(db: AsyncSession, run: m.AgentRun) -> str:
    """How sensitive what `run` says is, by what it read. `restricted` also when that
    cannot be found out."""
    context = run.context or {}
    if context.get("contains_restricted"):
        return _NEVER_LEAVES
    if of_systems(entries_of(context)) or _pins_confidential(context.get("context_manifest")):
        return _BY_RIGHT
    try:
        async with contained(db):
            agents = await _agents_heard(db, run)
            if await may_quote_confidential(db, agents):
                return _BY_RIGHT
    except Exception:
        logger.warning("run %s: could not tell what it read", run.id, exc_info=True)
        return _NEVER_LEAVES
    return USUAL


def _pins_confidential(manifest: object) -> bool:
    """Whether something above the usual is pinned to the turn. One that is restricted
    is not quoted unless it was read, which `contains_restricted` says."""
    if not isinstance(manifest, list):
        return False
    return any(
        isinstance(pin, dict) and pin.get("classification") not in (None, "public", USUAL)
        for pin in manifest
    )


async def _agents_heard(db: AsyncSession, run: m.AgentRun) -> list[m.Agent]:
    """The agent of `run` and those that worked in its chat: their answers are in it."""
    ids = {run.agent_id}
    if session_id := (run.context or {}).get("chat_session_id"):
        ids |= set(
            await db.scalars(
                select(m.AgentRun.agent_id)
                .where(
                    m.AgentRun.tenant_id == run.tenant_id,
                    m.AgentRun.context["chat_session_id"].astext == str(session_id),
                )
                .distinct()
            )
        )
    return list(
        await db.scalars(
            select(m.Agent).where(m.Agent.id.in_(ids), m.Agent.tenant_id == run.tenant_id)
        )
    )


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
