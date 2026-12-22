"""May the data a tool call touches reach whoever asked for it.

The one decision every tool gate takes. A wrong "allowed" shows somebody what
the source system hides from them, so whatever cannot be told is blocked.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.areas import call_areas, is_data_system
from oc8.data_rights.asker import UNIDENTIFIED, Asker
from oc8.data_rights.releases import (
    ALL_AREAS,
    areas_of_departments,
    areas_through_agent,
    live_member,
    shares_name,
    team_departments,
)


@dataclass(frozen=True)
class DataVerdict:
    allowed: bool
    reason: Literal[
        "own_login",
        "automatic",
        "released",
        "agent_released",
        "review",
        "no_data",
        "not_released",
        "unplaced",
        "unidentified",
    ]
    #: The areas the call touches; empty when it touches none or cannot be
    #: placed.
    areas: frozenset[str]


async def decide_data(
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    arguments: Mapping[str, Any],
    own_account: bool,
    now: datetime | None = None,
) -> DataVerdict:
    """Whether `agent` may make this call for `asker`; the first rule that
    applies decides. A connection of another organisation is blocked first.

    `own_account`: the call runs on the asker's OWN login, so the source
    system decides what they see. An unidentified asker has none: a login the
    run may borrow, like a trigger creator's, is somebody else's.

    1. no data system, or a call that returns no records: allowed
    2. the asker's own login: allowed
    3. automatic work: allowed, unplaced calls included; the agent's frame,
       narrowing and guardrails hold it
    4. areas released to a team department of the person cover the call
    5. the agent is released to one of those departments, or to the outside
       people it answers, for these areas or for everything it can reach.
       Neither 4 nor 5 holds for a name that more than one system has
    6. the agent existed before data rights and its review still runs:
       allowed, unplaced calls included; never the organisation's assistant
    7. a call that cannot be placed: blocked
    8. blocked
    """
    if conn.tenant_id != agent.tenant_id:
        return DataVerdict(False, "not_released", frozenset())
    if not is_data_system(conn):
        return DataVerdict(True, "no_data", frozenset())
    placed = call_areas(conn, tool, arguments)
    if placed is not None and not placed:
        return DataVerdict(True, "no_data", frozenset())
    areas = placed or frozenset()

    departments: frozenset[uuid.UUID] = frozenset()
    if asker.kind == "person":
        member = await live_member(db, asker.member_id) if asker.member_id is not None else None
        if member is None or member.tenant_id != agent.tenant_id:
            asker = UNIDENTIFIED  # gone since the run began
        elif not own_account:
            departments = await team_departments(db, member)
    if own_account and asker.kind != "unidentified":
        return DataVerdict(True, "own_login", areas)
    if asker.kind == "automatic":
        return DataVerdict(True, "automatic", areas)

    releases_apply = bool(asker.outside or departments) and not await shares_name(db, conn)
    if (
        releases_apply
        and placed is not None
        and placed
        <= await areas_of_departments(
            db, tenant_id=agent.tenant_id, department_ids=departments, tool_key=conn.name
        )
    ):
        return DataVerdict(True, "released", areas)

    # As stored now: a run holds its agent for as long as it works, and an
    # administrator may have ended the review or archived the agent since.
    live = (
        await db.execute(
            select(m.Agent.is_tenant_assistant, m.Agent.data_rights_review_until).where(
                m.Agent.id == agent.id,
                m.Agent.tenant_id == agent.tenant_id,
                m.Agent.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if live is not None and releases_apply:
        through = await areas_through_agent(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            department_ids=None if asker.outside else departments,
            tool_key=conn.name,
        )
        if ALL_AREAS in through or (placed is not None and placed <= through):
            return DataVerdict(True, "agent_released", areas)

    if (
        live is not None
        and not live.is_tenant_assistant
        and live.data_rights_review_until is not None
        and live.data_rights_review_until > (now or datetime.now(UTC))
    ):
        return DataVerdict(True, "review", areas)
    if placed is None:
        return DataVerdict(False, "unplaced", areas)
    return DataVerdict(False, "not_released" if asker.kind == "person" else "unidentified", areas)
