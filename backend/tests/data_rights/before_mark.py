"""The rights checks over many runs as they stood before migration 0189, which
read everything from `agent_run.context`: the reference their faster successors
are held to (`test_run_mark`). Never to be adapted to them."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import ColumnElement, and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.chat.live import timeline_runs
from oc8.data_rights import touched
from oc8.data_rights.releases import (
    agents_released_in_full,
    in_review_sql,
    live_member,
    release_for,
    system_of,
    team_departments,
)
from oc8.data_rights.results import shared
from oc8.data_rights.touched import AREAS_KEY, OUTSIDE_WORDS, UNASKED_KEY, Sight
from oc8.db.lists import one_of
from oc8.runtime.person import Whose, _whose_columns, is_conversation_of_sql, run_columns


async def distinct_entries(
    db: AsyncSession, stored: ColumnElement[Any], *where: ColumnElement[bool]
) -> frozenset[str]:
    entries = stored[AREAS_KEY]
    return frozenset(
        await db.scalars(
            select(func.jsonb_array_elements_text(entries))
            .where(stored.has_key(AREAS_KEY), *where, func.jsonb_typeof(entries) == "array")
            .distinct()
        )
    )


async def sight(
    db: AsyncSession,
    *,
    member_id: uuid.UUID | None,
    entries: Collection[str],
    agent: m.Agent | None = None,
) -> Sight:
    outside = frozenset(entries) & {OUTSIDE_WORDS}
    of_systems = touched.of_systems(entries)
    member = await live_member(db, member_id) if member_id is not None and of_systems else None
    if member is None:
        return Sight(outside, {})
    departments = await team_departments(db, member)
    systems = await touched.systems_in_use(db, member.tenant_id)
    seen: set[str] = set(outside)
    for entry in set(of_systems):
        owner = touched.member_of(entry)
        if owner is not None:
            if owner == member.id:
                seen.add(entry)
            continue
        system, areas = touched.area_of(entry)
        for conn in systems.get(system, []):
            if await release_for(
                db, conn=conn, departments=departments, outside=False, areas=areas, agent=agent
            ):
                seen.add(entry)
                break
    named: dict[str, set[tuple[str, str]]] = {}
    for conns in systems.values():
        for conn in conns:
            named.setdefault(conn.name, set()).add(system_of(conn))
    unseen: dict[str, set[str]] = {}
    for entry in filter(touched.of_a_release, set(entries) - seen):
        for conn in systems.get(touched.area_of(entry)[0], []):
            if len(named[conn.name]) == 1:
                unseen.setdefault(conn.name, set()).add(entry)
    if not unseen or not departments:
        return Sight(frozenset(seen), {})
    through: dict[uuid.UUID, set[str]] = {}
    for agent_id, name in await agents_released_in_full(
        db, tenant_id=member.tenant_id, department_ids=departments, tool_keys=unseen
    ):
        through.setdefault(agent_id, set()).update(unseen[name])
    return Sight(frozenset(seen), {a: frozenset(added) for a, added in through.items()})


async def readable_runs(
    db: AsyncSession,
    *among: ColumnElement[bool],
    member_id: uuid.UUID | None,
    stored: ColumnElement[Any] | None = None,
) -> ColumnElement[bool]:
    stored = m.AgentRun.context.expression if stored is None else stored
    entries = await distinct_entries(db, stored, *among)
    if not entries:
        return true()
    looked = await sight(db, member_id=member_id, entries=entries)
    reviewed = select(m.Agent.id).where(in_review_sql())
    ways = [
        *looked.shown_sql(stored, m.AgentRun.agent_id.expression),
        and_(
            m.AgentRun.agent_id.in_(reviewed),
            touched.holds_only(stored, looked.seen | shared(entries)),
        ),
    ]
    if member_id is not None:
        ways.append(
            and_(
                stored[UNASKED_KEY].astext.is_distinct_from("true"),
                is_conversation_of_sql(run_columns(), member_id),
            )
        )
    return or_(*ways)


async def whose_runs(db: AsyncSession, run_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Whose]:
    rows = await db.execute(
        select(m.AgentRun.id, *_whose_columns(run_columns())).where(
            one_of(m.AgentRun.id, list(run_ids))
        )
    )
    return {
        rid: Whose(member_id=member, autonomous=bool(own), steered_by=steerer, answered_by=answerer)
        for rid, member, own, steerer, answerer in rows
    }


async def activity(
    db: AsyncSession, *, tenant: uuid.UUID, member_id: uuid.UUID, limit: int
) -> list[uuid.UUID]:
    readable = await readable_runs(db, m.AgentRun.tenant_id == tenant, member_id=member_id)
    event = m.ActivityEvent
    of_run = select(m.AgentRun.id).where(m.AgentRun.id == event.run_id, readable)
    return list(
        await db.scalars(
            select(event.id)
            .where(or_(event.run_id.is_(None), of_run.exists()))
            .order_by(event.ts.desc(), event.id.desc())
            .limit(limit)
        )
    )


async def reports(
    db: AsyncSession, *, agents: Collection[uuid.UUID], member_id: uuid.UUID, limit: int
) -> list[uuid.UUID]:
    run = m.AgentRun
    readable = await readable_runs(db, run.agent_id.in_(agents), member_id=member_id)
    return list(
        await db.scalars(
            select(run.id)
            .where(
                run.agent_id.in_(agents),
                run.state == "done",
                run.source != "rehearsal",
                func.jsonb_array_length(run.context["rendered_components"]) > 0,
                readable,
            )
            .order_by(run.updated_at.desc())
            .limit(limit)
        )
    )


async def timeline(
    db: AsyncSession, *, agent: m.Agent, member: m.OrgMember, all_runs: bool, reaches_runs: bool
) -> list[uuid.UUID]:
    """All of it, newest first."""
    runs = timeline_runs(agent=agent, member=member, all_runs=all_runs, reaches_runs=reaches_runs)
    rows = await db.scalars(runs.order_by(m.AgentRun.created_at.desc(), m.AgentRun.id.desc()))
    return [run.id for run in rows]
