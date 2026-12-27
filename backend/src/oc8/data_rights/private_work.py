"""Whether the work of a run began in a private conversation: a chat with Oscar, with an
agent of somebody's own, or a temporary one. What is said there is for that person alone,
so nothing of it may become something others read, however many runs lie between."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.causal import causal_ancestors, has_causal_link
from oc8.data_rights.pins import pinned_ids
from oc8.data_rights.touched import flow_agent_runs, handed_to
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none

#: On a card, and in the context of the run that gets its reason: an agent that decided
#: for somebody wrote it, out of a conversation of theirs.
PRIVATE_WORDS_KEY: Final = "private_words"


async def began_in_private(db: AsyncSession, run: m.AgentRun) -> bool:
    """Up the causal chain of `run`, and from each run on it over the handoff or the flow
    it works for. True as well where that can no longer be told."""
    waiting, seen = [run], set[uuid.UUID]()
    while waiting:
        current = waiting.pop()
        if current.id in seen:
            continue
        chain = [current]
        async for ancestor in causal_ancestors(db, current, through_decisions=True):
            chain.append(ancestor)
        top = chain[-1]
        if has_causal_link(top, through_decisions=True):
            # The walk ends after so many links and goes on from there. Where it got no
            # further, the run before is gone, or the chain is a circle.
            if top is current or top.id in seen:
                return True
            waiting.append(chain.pop())
        if await _got_private_words(db, {one.id for one in chain}):
            return True
        for one in chain:
            seen.add(one.id)
            if await _is_private(db, one):
                return True
            pinned = await _pinned(db, one)
            if pinned is None:
                return True
            waiting += pinned
            runs, flows = await handed_to(db, one)
            if one is top and not runs and not flows and not await _is_a_beginning(db, one):
                return True
            behind = await _set_off_by(db, flows)
            if behind is None:
                return True
            handed = await db.scalars(select(m.AgentRun).where(one_of(m.AgentRun.id, runs)))
            waiting += [*behind, *handed]
    return False


async def _is_private(db: AsyncSession, run: m.AgentRun) -> bool:
    from oc8.chat.temporary import in_temporary_chat

    if await _is_somebodys_own(db, run.agent_id) or await in_temporary_chat(db, run.context):
        return True
    chat_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    if chat_id is None:
        return run.source == "chat"
    return await _is_private_chat(db, chat_id)


async def _is_private_chat(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    chat = await db.get(m.ChatSession, chat_id)
    return chat is None or chat.temporary or await _is_somebodys_own(db, chat.agent_id)


async def _pinned(db: AsyncSession, run: m.AgentRun) -> list[m.AgentRun] | None:
    """The runs pinned to the turn `run` answers. None: a private chat is, or what is
    pinned is gone."""
    pins = pinned_ids((run.context or {}).get("context_manifest"))
    for chat_id in pins.get("chat_session", ()):
        if await _is_private_chat(db, chat_id):
            return None
    ids = pins.get("run", set())
    runs = list(await db.scalars(select(m.AgentRun).where(one_of(m.AgentRun.id, ids))))
    return runs if len(runs) == len(ids) else None


async def _got_private_words(db: AsyncSession, runs: Collection[uuid.UUID]) -> bool:
    """Asked of the database: a decision may arrive while the run works."""
    marked = select(m.AgentRun.id).where(
        one_of(m.AgentRun.id, runs), m.AgentRun.context.has_key(PRIVATE_WORDS_KEY)
    )
    return await db.scalar(marked.limit(1)) is not None


async def _is_somebodys_own(db: AsyncSession, agent_id: uuid.UUID) -> bool:
    """Oscar is, to each who talks to him."""
    from oc8.departments.personal import withholds_content_from_trail

    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.is_tenant_assistant:
        return True
    return await withholds_content_from_trail(db, agent_id)


async def _is_a_beginning(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether work may begin with `run`, which names nothing before it. A handoff that a
    person raised by hand is their own word to others."""
    if run.source != "handoff":
        return run.source not in ("delegation", "decision")
    by_hand = (
        select(m.Handoff.id)
        .join(m.OrgMember, m.OrgMember.subject_uuid == m.Handoff.created_by)
        .where(
            m.Handoff.tenant_id == run.tenant_id,
            m.OrgMember.tenant_id == run.tenant_id,
            m.Handoff.target_task_id == run.task_id,
            m.Handoff.source_task_id.is_(None),
        )
    )
    return await db.scalar(by_hand.limit(1)) is not None


async def _set_off_by(db: AsyncSession, flows: Collection[uuid.UUID]) -> list[m.AgentRun] | None:
    """The runs whose ending set these flows off, also over other flows. None: that cannot
    be told, or an agent of somebody's own worked in one of them."""
    from oc8.collab.flow_finished import AGENT_RUN_FINISHED, run_behind

    waiting, seen, found = list(flows), set[uuid.UUID](), list[m.AgentRun]()
    while waiting:
        flow_id = waiting.pop()
        if flow_id in seen:
            continue
        seen.add(flow_id)
        flow = await db.get(m.FlowRun, flow_id)
        if flow is None:
            return None
        runs = {one for one in await flow_agent_runs(db, flow) if one is not None}
        if await _got_private_words(db, runs) or await _decided_in_private(db, flow_id):
            return None
        held = one_of(m.AgentRun.id, runs)
        for agent_id in await db.scalars(select(m.AgentRun.agent_id).where(held).distinct()):
            if await _is_somebodys_own(db, agent_id):
                return None
        behind = run_behind(flow.trigger_key)
        if behind is None:
            continue
        event, run_id = behind
        if event != AGENT_RUN_FINISHED:
            waiting.append(run_id)
            continue
        first = await db.get(m.AgentRun, run_id)
        if first is None:
            return None
        found.append(first)
    return found


async def _decided_in_private(db: AsyncSession, flow_id: uuid.UUID) -> bool:
    """Later stages may be told the reason of an approval stage."""
    card = select(m.ApprovalRequest.id).where(
        m.ApprovalRequest.action_type == "flow_approval",
        m.ApprovalRequest.payload["flow_run_id"].astext == str(flow_id),
        m.ApprovalRequest.payload.has_key(PRIVATE_WORDS_KEY),
    )
    return await db.scalar(card.limit(1)) is not None


__all__ = ["PRIVATE_WORDS_KEY", "began_in_private"]
