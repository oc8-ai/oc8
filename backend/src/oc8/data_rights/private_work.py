"""Whether the work of a run began in a private conversation: a chat with Oscar, with an
agent of somebody's own, or a temporary one. What is said there is for that person alone,
so nothing of it may become something others read, however many runs lie between."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.connections.causal import causal_ancestors, has_causal_link
from oc8.data_rights.pins import pinned_ids
from oc8.data_rights.touched import flow_agent_runs, handed_to, runs_behind, told_before
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none

#: On a card, and in the context of the run that gets its reason: an agent that decided
#: for somebody wrote it, out of a conversation of theirs.
PRIVATE_WORDS_KEY: Final = "private_words"
#: Sources of a run that goes on with the work of others.
_AFTER_OTHERS: Final = ("delegation", "decision", "handoff", "flow")


async def began_in_private(db: AsyncSession, run: m.AgentRun) -> bool:
    """Up the causal chain of `run`, and from each run on it over the handoff or the flow
    it works for, what is pinned to it and what its conversation told it before. True as
    well where that can no longer be told."""
    walk = _Walk(db, waiting=[run])
    while walk.waiting:
        current = walk.waiting.pop()
        if current.id in walk.seen:
            continue
        chain = [current]
        async for ancestor in causal_ancestors(db, current, through_decisions=True):
            chain.append(ancestor)
        top = chain[-1]
        if has_causal_link(top, through_decisions=True):
            # The walk ends after so many links and goes on from there. Where it got no
            # further, the run before is gone, or the chain is a circle.
            if top is current or top.id in walk.seen:
                return True
            walk.waiting.append(chain.pop())
        if await _got_private_words(db, {one.id for one in chain}):
            return True
        for one in chain:
            walk.seen.add(one.id)
            if await _is_private(db, one) or await walk.told_in_private(one):
                return True
            runs, flows = await handed_to(db, one)
            if one is top and not runs and not flows and not await _is_a_beginning(db, one):
                return True
            behind = await _set_off_by(db, flows)
            if behind is None:
                return True
            handed = await db.scalars(select(m.AgentRun).where(one_of(m.AgentRun.id, runs)))
            walk.waiting += [*behind, *handed]
    return False


@dataclass
class _Walk:
    db: AsyncSession
    #: Still to be followed back.
    waiting: list[m.AgentRun]
    seen: set[uuid.UUID] = field(default_factory=set)
    #: Those whose words were read again.
    read: set[uuid.UUID] = field(default_factory=set)

    async def told_in_private(self, run: m.AgentRun) -> bool:
        """What `run` read beside its task. True: something private, or what is gone."""
        context = run.context or {}
        if await self._pinned([context.get("context_manifest")]):
            return True
        return await self._read_again(
            await told_before(self.db, run),
            agent_id=run.agent_id,
            chat_id=uuid_or_none(context.get("chat_session_id")),
        )

    async def _pinned(self, manifests: Iterable[object]) -> bool:
        chats, runs = set[uuid.UUID](), set[uuid.UUID]()
        for pins in map(pinned_ids, manifests):
            chats |= pins.get("chat_session", set())
            runs |= pins.get("run", set())
        for chat_id in chats:
            chat = await self.db.get(m.ChatSession, chat_id)
            if chat is None or await _is_private_chat(self.db, chat):
                return True
            behind = await runs_behind(self.db, m.ChatMessage.session_id == chat_id)
            if await self._read_again(
                set(behind.values()), agent_id=chat.agent_id, chat_id=chat_id
            ):
                return True
        return bool(runs) and not await self._follow(runs)

    async def _read_again(
        self, runs: set[uuid.UUID], *, agent_id: uuid.UUID, chat_id: uuid.UUID | None
    ) -> bool:
        """`runs` of one conversation, the plain turns of a long one all at once."""
        runs = runs - self.read - self.seen
        self.read |= runs
        if not runs:
            return False
        if await _got_private_words(self.db, runs):
            return True
        context = m.AgentRun.context
        these = one_of(m.AgentRun.id, runs)
        apart = or_(
            m.AgentRun.agent_id != agent_id,
            context["chat_session_id"].astext.is_distinct_from(str(chat_id) if chat_id else None),
            m.AgentRun.source.in_(_AFTER_OTHERS),
            context.has_any(array(["wake_of_run_id", "parent_run_id", FLOW_ROOT_KEY])),
        )
        self.waiting += await self.db.scalars(select(m.AgentRun).where(these, apart))
        manifest = context["context_manifest"]
        pinning = or_(*(manifest.contains([{"kind": kind}]) for kind in ("chat_session", "run")))
        return await self._pinned(await self.db.scalars(select(manifest).where(these, pinning)))

    async def _follow(self, runs: set[uuid.UUID]) -> bool:
        """False: one of them is gone."""
        found = list(await self.db.scalars(select(m.AgentRun).where(one_of(m.AgentRun.id, runs))))
        self.waiting += found
        return len(found) == len(runs)


async def _is_private(db: AsyncSession, run: m.AgentRun) -> bool:
    from oc8.chat.temporary import is_temporary_run

    if await _is_somebodys_own(db, run.agent_id) or is_temporary_run(run.context):
        return True
    chat_id = uuid_or_none((run.context or {}).get("chat_session_id"))
    if chat_id is None:
        return run.source == "chat"
    chat = await db.get(m.ChatSession, chat_id)
    return chat is None or await _is_private_chat(db, chat)


async def _is_private_chat(db: AsyncSession, chat: m.ChatSession) -> bool:
    return chat.temporary or await _is_somebodys_own(db, chat.agent_id)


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
