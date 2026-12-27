"""Where private words come into the work of agents: a chat with Oscar, with an agent of
somebody's own or a temporary one, and a reason such an agent gave for a decision. What is
said there is for that person alone, so nothing of it may become something others read.

The run they come in at gets an entry among those of what it read
(`touched.PRIVATE_WORDS`), which goes wherever these go. It hides nothing from anybody."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import Any, Final

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.causal import causal_ancestors, has_causal_link
from oc8.data_rights.touched import AREAS_KEY, PRIVATE_WORDS, handed_to, run_mark
from oc8.ids import uuid_or_none

#: On a card, and in the context a run is made with: an agent that decided for somebody
#: wrote the reason.
PRIVATE_WORDS_KEY: Final = "private_words"
#: Sources of a run that names no other: a person, the clock or an event began it.
_BEGINNINGS: Final = ("manual", "cron", "event", "webhook", "chat", "rehearsal", "batch")
#: Pins that quote what somebody said or an agent did.
_TOLD: Final = ("run", "chat_session", "file", "approval", "responsibility")
#: Pins of what was set up.
_SET_UP: Final = (
    "agent",
    "department",
    "skill",
    "flow",
    "knowledge_base",
    "data_source",
    "source_file",
    "thing",
)


async def holds_private_words(db: AsyncSession, run: m.AgentRun) -> bool:
    """As stored now: a decision may arrive while the run works. True as well for a run
    that does not say (`AgentRun.says_private_words`)."""
    held = run_mark()[AREAS_KEY].contains([PRIVATE_WORDS])
    says_none = select(m.AgentRun.id).where(
        m.AgentRun.id == run.id,
        m.AgentRun.says_private_words.is_(True),
        held.is_not(True),
    )
    return await db.scalar(says_none) is None


async def begins_in_private(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether private words come in with `run` itself, not with what it was told by
    others. True as well where it does not say, or not any more, what it goes on from."""
    from oc8.chat.temporary import is_temporary_run

    context = run.context if isinstance(run.context, dict) else {}
    if context.get(PRIVATE_WORDS_KEY) or is_temporary_run(context):
        return True
    if await _is_somebodys_own(db, run.agent_id):
        return True
    chat_id = uuid_or_none(context.get("chat_session_id"))
    if chat_id is not None and await private_chats(db, {chat_id}):
        return True
    if chat_id is None and (run.source == "chat" or context.get("chat_session_id")):
        return True
    if has_causal_link(run, through_decisions=True):
        async for _before in causal_ancestors(db, run, through_decisions=True):
            return False
        return True
    runs, flows = await handed_to(db, run)
    if runs:
        return False
    if run.source == "handoff":
        return not await _was_handed_openly(db, run, by_a_flow=bool(flows))
    return not flows and run.source not in _BEGINNINGS


async def private_chats(db: AsyncSession, chats: Collection[uuid.UUID]) -> bool:
    """Whether one of the chats is private, or gone."""
    for chat_id in chats:
        chat = await db.get(m.ChatSession, chat_id)
        if chat is None or chat.temporary or await _is_somebodys_own(db, chat.agent_id):
            return True
    return False


def pins_nobody_can_tell(manifest: object) -> bool:
    """Whether a turn's manifest names what cannot be looked up, or of a kind that may
    quote anything."""
    entries = manifest if isinstance(manifest, list) else []
    return any(
        not isinstance(entry, Mapping)
        or entry.get("kind") not in (*_TOLD, *_SET_UP)
        or (entry.get("kind") in _TOLD and uuid_or_none(entry.get("id")) is None)
        for entry in entries
    )


def notes_that_say_none() -> Any:
    """The queried note surely holds no private words: it has no such entry, and a person
    wrote it or a run that would say so."""
    source = m.MemoryRecord.source_run_id
    runs = select(m.AgentRun.id).where(m.AgentRun.says_private_words.is_(True))
    held = m.MemoryRecord.record_metadata[AREAS_KEY].contains([PRIVATE_WORDS])
    by_person = and_(m.MemoryRecord.origin == "manual", source.is_(None))
    return and_(held.is_not(True), or_(by_person, source.in_(runs)))


async def notes_hold_private_words(db: AsyncSession, notes: Collection[m.MemoryRecord]) -> bool:
    ids = {note.id for note in notes}
    if not ids:
        return False
    these = select(m.MemoryRecord.id).where(m.MemoryRecord.id.in_(ids), notes_that_say_none())
    return bool(ids - set(await db.scalars(these)))


async def _is_somebodys_own(db: AsyncSession, agent_id: uuid.UUID) -> bool:
    """Oscar is, to each who talks to him."""
    from oc8.departments.personal import withholds_content_from_trail

    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.is_tenant_assistant:
        return True
    return await withholds_content_from_trail(db, agent_id)


async def _was_handed_openly(db: AsyncSession, run: m.AgentRun, *, by_a_flow: bool) -> bool:
    """Whether no run is behind the handoff `run` works on, and none is missing: a flow
    raised it, or a person by hand, which is their own word to others."""
    raised = select(m.Handoff.id).where(
        m.Handoff.tenant_id == run.tenant_id,
        m.Handoff.target_task_id == run.task_id,
        m.Handoff.source_task_id.is_(None),
    )
    if not by_a_flow:
        raised = raised.join(m.OrgMember, m.OrgMember.subject_uuid == m.Handoff.created_by).where(
            m.OrgMember.tenant_id == run.tenant_id
        )
    return await db.scalar(raised.limit(1)) is not None


__all__ = [
    "PRIVATE_WORDS_KEY",
    "begins_in_private",
    "holds_private_words",
    "notes_hold_private_words",
    "notes_that_say_none",
    "pins_nobody_can_tell",
    "private_chats",
]
