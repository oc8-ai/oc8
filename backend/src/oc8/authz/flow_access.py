"""Who may manage and who may see a flow, by the department that owns it.

A flow's owning department `D` is its CURRENT version's
`flow_version.department_id` (the spec's `trigger.from_department_id`, set at
insert); a run's `D` is its own version's. `D` is None when the version names
no usable department -- a plugin flow, a legacy spec -- and such a flow is
tenant-wide only, both to see and to manage.

**Manage** (publish, archive, layout, cancel runs): tenant-wide `flow:manage`,
or a live seat in `D` whose `flow_manage` toggle is on. **Flow triggers**:
tenant-wide `flow:manage` AND `trigger:manage`, or that same toggle in `D`.
**View**: `flow:view` held tenant-wide (`tenant_wide_read`: the token floor or
a built-in role, never a tenant-defined role), or any live seat in `D`. Not
`scope.is_unrestricted` -- that is `approval:view_any` / `all_departments`, an
approvals grant that says nothing about flows (the `agents.repo` doctrine).

Like `require_agent_write`, nothing here reads a permission string off a seat:
`flow:manage` and `trigger:manage` stay tenant-wide and NEVER_DELEGATABLE
(decision C), and the seat's right is the `flow_manage` column alone. The
predicates are pure -- an `Authority` and a `DepartmentScope` in, a bool or a
set out -- so a route, a trigger fire and the Copilot ask the same question.

The two set-valued helpers return None for "every department, and flows with
no owner too" -- a tenant-wide holder has no finite set, and an empty set is
the opposite answer. Read None BEFORE building a filter.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import select

from oc8 import models as m
from oc8.authz.authority import tenant_wide_read
from oc8.authz.permissions import AGENT, FLOW, MANAGE, TRIGGER, VIEW, perm
from oc8.db.lists import one_of

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sqlalchemy.ext.asyncio import AsyncSession

    from oc8.authz.authority import Authority
    from oc8.authz.scope import DepartmentScope

FLOW_MANAGE = perm(FLOW, MANAGE)
FLOW_VIEW = perm(FLOW, VIEW)
TRIGGER_MANAGE = perm(TRIGGER, MANAGE)
AGENT_VIEW = perm(AGENT, VIEW)


def manages_all_flows(authority: Authority) -> bool:
    """Tenant-wide `flow:manage`: every flow, those without an owner too."""
    return FLOW_MANAGE in authority.tenant_wide


def may_manage_flow(
    authority: Authority, scope: DepartmentScope, department_id: uuid.UUID | None
) -> bool:
    """May this caller manage a flow owned by `department_id`?"""
    if manages_all_flows(authority):
        return True
    if department_id is None:
        return False
    return department_id in scope.flow_manage_departments


def may_manage_flow_triggers(
    authority: Authority, scope: DepartmentScope, department_id: uuid.UUID | None
) -> bool:
    """May this caller add, edit or remove triggers of a flow owned by
    `department_id`? Tenant-wide needs both `flow:manage` and `trigger:manage`;
    the seat toggle covers both in its department."""
    if manages_all_flow_triggers(authority):
        return True
    if department_id is None:
        return False
    return department_id in scope.flow_manage_departments


def may_manage_flow_triggers_anywhere(authority: Authority, scope: DepartmentScope) -> bool:
    """May this caller manage the triggers of SOME flow? Asked where no flow
    is named (the trigger source picker)."""
    return (manages_all_flows(authority) and TRIGGER_MANAGE in authority.tenant_wide) or bool(
        scope.flow_manage_departments
    )


def may_manage_flow_anywhere(authority: Authority, scope: DepartmentScope) -> bool:
    """The coarse door's question: may this caller manage SOME flow? Asked
    before the target flow or its department is known."""
    return manages_all_flows(authority) or bool(scope.flow_manage_departments)


def flow_manage_departments(
    authority: Authority, scope: DepartmentScope
) -> frozenset[uuid.UUID] | None:
    """Where this caller manages flows: None for everywhere (tenant-wide),
    otherwise the departments of their `flow_manage` seats."""
    if manages_all_flows(authority):
        return None
    return scope.flow_manage_departments


def may_view_flow(
    authority: Authority, scope: DepartmentScope, department_id: uuid.UUID | None
) -> bool:
    """May this caller see a flow (or a run) owned by `department_id`? A flow
    with no owner only for a tenant-wide `flow:view` holder."""
    if tenant_wide_read(authority, FLOW_VIEW):
        return True
    return department_id is not None and department_id in scope.viewable


def may_view_flows_anywhere(authority: Authority, scope: DepartmentScope) -> bool:
    """The read door's question: may this caller see SOME flow? `flow:view`
    held tenant-wide (the token floor or a built-in role: it is not
    delegatable, so no tenant-defined role carries it), or a live seat
    anywhere. Asked before any flow is loaded."""
    return FLOW_VIEW in authority.tenant_wide or bool(scope.viewable)


def viewable_flow_departments(
    authority: Authority, scope: DepartmentScope
) -> frozenset[uuid.UUID] | None:
    """Where this caller sees flows: None for everywhere (tenant-wide
    `flow:view`), otherwise the departments of their live seats -- never
    widened by `scope.is_unrestricted`. Flows with no owner only under None."""
    if tenant_wide_read(authority, FLOW_VIEW):
        return None
    return scope.viewable


def manages_all_flow_triggers(authority: Authority) -> bool:
    """Tenant-wide `flow:manage` AND `trigger:manage`: every flow's triggers."""
    return manages_all_flows(authority) and TRIGGER_MANAGE in authority.tenant_wide


async def may_listen_through(
    db: AsyncSession, authority: Authority, scope: DepartmentScope, agent_id: uuid.UUID
) -> bool:
    """May this caller set a flow's capa-event trigger to listen through
    `agent_id` -- list it, read setting choices through its login, save it?
    A tenant-wide trigger manager may use any of the flow's agents; anyone
    else only an agent they can see (`agents.repo.visible_agent`), so a
    `flow_manage` seat never reads through another department's login."""
    if manages_all_flow_triggers(authority):
        return True
    from oc8.agents.repo import visible_agent

    return (
        await visible_agent(
            db,
            scope=scope,
            tenant_wide=tenant_wide_read(authority, AGENT_VIEW),
            agent_id=agent_id,
        )
        is not None
    )


async def flow_department(db: AsyncSession, flow: m.Flow) -> uuid.UUID | None:
    """The owning department of `flow`: its current version's. None when it
    has no current version or that version has no usable owner."""
    if flow.current_version_id is None:
        return None
    department_id: uuid.UUID | None = (
        await db.execute(
            select(m.FlowVersion.department_id).where(
                m.FlowVersion.id == flow.current_version_id,
                m.FlowVersion.tenant_id == flow.tenant_id,
            )
        )
    ).scalar_one_or_none()
    return department_id


async def flow_departments(
    db: AsyncSession, flows: Iterable[m.Flow]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """`flow_department` for many flows in one query, by flow id."""
    flows = list(flows)
    version_ids = [f.current_version_id for f in flows if f.current_version_id is not None]
    owners: dict[uuid.UUID, uuid.UUID | None] = {}
    if version_ids:
        rows = await db.execute(
            select(m.FlowVersion.id, m.FlowVersion.department_id).where(
                one_of(m.FlowVersion.id, version_ids),
                m.FlowVersion.tenant_id.in_({f.tenant_id for f in flows}),
            )
        )
        owners = {version_id: department_id for version_id, department_id in rows.all()}
    return {
        f.id: owners.get(f.current_version_id) if f.current_version_id is not None else None
        for f in flows
    }
