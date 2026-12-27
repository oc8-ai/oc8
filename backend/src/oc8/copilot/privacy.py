"""A member's chats with Oscar are that member's alone.

Oscar is the tenant Assistant (`Agent.is_tenant_assistant`). The rule, for
every person and every agent acting for one, whatever they may manage:

* a chat session with Oscar is read, answered and changed by its member only
  (`api.v1._chat_common.session_owned_by_caller`);
* a run of Oscar's -- a turn, a follow-up, a wake-up -- shows its member only,
  and nobody when it names no member (fail closed): `others_oscar_run` in a
  query, `is_others_oscar_run` for a loaded run. To everybody else it does not
  exist: a 404, and silently absent from lists and counts;
* what names Oscar but no run (an activity line) shows nobody, since no member
  can be told from it: `oscar_agent_ids`.

A run Oscar DELEGATED carries the chat's id but belongs to the other agent, and
follows that agent's rules. Usage totals and Oscar's own configuration are
nobody's chat. Server jobs do not ask here.

`reader` is always the member id of the person reading
(`DepartmentScope.member_id`), None for a caller with no member row, who reads
no such run at all. Never a sign-in name: it is unique among live members only,
so a removed member's can be somebody else's by now. What names a member only
by sign-in name, or a chat that is deleted, shows nobody: the rule for every
agent's runs (`runtime.person`).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, false, not_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.models.chat import ChatSession
from oc8.models.core import Agent
from oc8.models.ops import Task
from oc8.models.run import AgentRun
from oc8.runtime.person import (
    conversation_member_sql,
    ctx_text,
    is_conversation_of_sql,
    run_columns,
    run_literals,
)


def oscar_agent_ids() -> Select[tuple[uuid.UUID]]:
    """The tenant's Assistant, as a statement (tenant-scoped by RLS)."""
    return select(Agent.id).where(Agent.is_tenant_assistant.is_(True))


def others_oscar_run(
    reader: uuid.UUID | None, *, agent_id: Any = AgentRun.agent_id
) -> ColumnElement[bool]:
    """The queried run is Oscar's and not `reader`'s. `agent_id` is the column
    naming the run's agent when the run itself may be missing (an outer join):
    a missing run of Oscar's is somebody else's."""
    return and_(
        agent_id.in_(oscar_agent_ids()),
        true() if reader is None else not_(is_conversation_of_sql(run_columns(), reader)),
    )


async def is_others_oscar_run(db: AsyncSession, run: Any, reader: uuid.UUID | None) -> bool:
    """`others_oscar_run` for a loaded run."""
    agent = await db.get(Agent, run.agent_id)
    if agent is None or not agent.is_tenant_assistant:
        return False
    return reader is None or await run_member(db, run) != reader


async def run_member(db: AsyncSession, run: Any) -> uuid.UUID | None:
    """The member whose conversation a loaded run belongs to."""
    return await db.scalar(select(conversation_member_sql(run_literals(run))))


def others_oscar_task(reader: uuid.UUID | None) -> ColumnElement[bool]:
    """The queried task is an Oscar chat's -- its title is the chat's first
    message -- and not one of `reader`'s own chats."""
    own = exists(
        select(ChatSession.id).where(
            ChatSession.task_id == Task.id,
            ChatSession.tenant_id == Task.tenant_id,
            ChatSession.member_id == reader if reader is not None else false(),
        )
    )
    return and_(
        Task.assigned_agent_id.is_not(None),
        Task.assigned_agent_id.in_(oscar_agent_ids()),
        not_(own),
    )


def readable_by_run(
    executing: Any, *, member: uuid.UUID | None, is_oscar: bool
) -> ColumnElement[bool]:
    """The queried run may be read by a TOOL of the run `executing`: itself,
    and any run but Oscar's; of Oscar's, those of the very chat `executing` works for, and
    for Oscar himself those of the member he is talking to (`run_member`)."""
    cols = run_columns()
    chat = (executing.context or {}).get("chat_session_id") if executing is not None else None
    allowed: list[ColumnElement[bool]] = [AgentRun.agent_id.not_in(oscar_agent_ids())]
    if executing is not None:
        allowed.append(AgentRun.id == executing.id)
    if chat:
        allowed.append(ctx_text(cols, "chat_session_id") == str(chat))
    if is_oscar and member is not None:
        allowed.append(is_conversation_of_sql(cols, member))
    return or_(*allowed)


async def oscar_run_members(
    db: AsyncSession, run_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """For each of `run_ids` that is a run of Oscar's: its member."""
    if not run_ids:
        return {}
    rows = await db.execute(
        select(AgentRun.id, conversation_member_sql(run_columns())).where(
            one_of(AgentRun.id, run_ids), AgentRun.agent_id.in_(oscar_agent_ids())
        )
    )
    return {row[0]: row[1] for row in rows.all()}


async def agent_of_chat(db: AsyncSession, session_id: uuid.UUID) -> uuid.UUID | None:
    """Who the audit names as the actor of what was proposed in a chat."""
    found: uuid.UUID | None = await db.scalar(
        select(ChatSession.agent_id).where(ChatSession.id == session_id)
    )
    return found


async def oscar_session_members(
    db: AsyncSession, session_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """For each of `session_ids` that is a chat with Oscar: its member."""
    if not session_ids:
        return {}
    rows = await db.execute(
        select(ChatSession.id, ChatSession.member_id).where(
            one_of(ChatSession.id, session_ids), ChatSession.agent_id.in_(oscar_agent_ids())
        )
    )
    return {row[0]: row[1] for row in rows.all()}


async def oscar_task_members(
    db: AsyncSession, task_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """For each of `task_ids` that is an Oscar chat's task: its member,
    None once the chat is gone."""
    if not task_ids:
        return {}
    rows = await db.execute(
        select(Task.id, ChatSession.member_id)
        .outerjoin(ChatSession, ChatSession.task_id == Task.id)
        .where(one_of(Task.id, task_ids), Task.assigned_agent_id.in_(oscar_agent_ids()))
    )
    return {row[0]: row[1] for row in rows.all()}


async def cards_of_others_chats(
    db: AsyncSession, cards: Collection[Any], reader: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """The approval cards Oscar raised in a chat that is not `reader`'s. Who
    may decide one still sees the card, but no way into the chat or its run."""
    agent_ids = {c.agent_id for c in cards if c.agent_id is not None}
    if not agent_ids:
        return frozenset()
    oscar = set(
        (await db.execute(oscar_agent_ids().where(one_of(Agent.id, agent_ids)))).scalars().all()
    )
    raised = [c for c in cards if c.agent_id in oscar]
    if not raised:
        return frozenset()
    run_of = {c.id: uuid_or_none((c.payload or {}).get("run_id")) for c in raised}
    runs = await oscar_run_members(db, {r for r in run_of.values() if r is not None})
    tasks = await oscar_task_members(db, {c.task_id for c in raised if c.task_id is not None})
    hidden: set[uuid.UUID] = set()
    for card in raised:
        run_id = run_of[card.id]
        member = runs.get(run_id) if run_id is not None else tasks.get(card.task_id)
        if member is None or member != reader:
            hidden.add(card.id)
    return frozenset(hidden)
