"""The flags on a page of runs as they were asked before: each run on its own.
The reference `test_page_flags` holds the page's one answer to. Never to be
adapted to it."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.repo import (
    RunReach,
    resolve_cancel_reach,
    resolve_run_reach,
    restrict_runs_to_reach,
)
from oc8.approvals.changed_system import shown_on_run
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import RUN_CONTROL
from oc8.authz.scope import HumanActor
from oc8.data_rights.asker import resolve_asker
from oc8.departments.repo import is_private_to
from oc8.runtime.person import whose_run
from oc8.runtime.run_inputs import may_stop_run
from oc8.runtime.states import TERMINAL, RunState


async def _reaches(
    db: AsyncSession, reach: RunReach, actor: HumanActor, run_id: uuid.UUID
) -> m.AgentRun | None:
    stmt = select(m.AgentRun).where(
        m.AgentRun.id == run_id, m.AgentRun.tenant_id == actor.principal.tenant_id
    )
    return (
        await db.execute(
            restrict_runs_to_reach(stmt, reach).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _takes_an_answer_of(db: AsyncSession, actor: HumanActor, run: m.AgentRun) -> bool:
    whose = await whose_run(db, run)
    writer = whose.answered_by
    return whose.autonomous or (writer is not None and writer == actor.member.id)


async def _private_to_caller(db: AsyncSession, actor: HumanActor, run: m.AgentRun) -> bool:
    located = (
        await db.execute(
            select(m.Agent.department_id, m.Department.kind)
            .join(m.Department, m.Department.id == m.Agent.department_id)
            .where(m.Agent.id == run.agent_id)
        )
    ).one_or_none()
    return located is not None and is_private_to(
        actor.scope, kind=located.kind, department_id=located.department_id
    )


async def reader_doors(
    request: Request, db: AsyncSession, actor: HumanActor, run_row: m.AgentRun
) -> dict[str, Any]:
    login = {
        "login_is_yours": (await resolve_asker(db, run_row)).member_id == actor.member.id,
        "system_changed": await shown_on_run(db, run_row, actor=actor),
    }
    if RunState(run_row.state) in TERMINAL:
        return login
    run_id = run_row.id
    may_answer = (
        await _reaches(db, await resolve_run_reach(request, db, actor, RUN_CONTROL), actor, run_id)
        is not None
        and not await _private_to_caller(db, actor, run_row)
        and await _takes_an_answer_of(db, actor, run_row)
    )
    stop_via: str | None = None
    if (
        await _reaches(db, await resolve_cancel_reach(request, db, actor), actor, run_id)
        is not None
    ):
        stop_via = "cancel"
    else:
        authority = await authority_for_principal(request, db, actor.principal)
        if await may_stop_run(
            db, run=run_row, member=actor.member, authority=authority, scope=actor.scope
        ):
            stop_via = "stop"
    return {"may_answer": may_answer, "stop_via": stop_via, **login}
