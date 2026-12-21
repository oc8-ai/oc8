"""`oc8.authz.flow_access`: who may manage and who may see a flow owned by a
department, answered from `Authority` and `DepartmentScope` alone.

The rule (spec "Corrected after builder check"): a tenant-wide `flow:manage`
holder manages every flow; otherwise a live seat in the owning department `D`
with the `flow_manage` toggle. Seeing needs tenant-wide `flow:view` or any seat
in `D`. A flow with no usable `D` (NULL) is tenant-wide only, both ways.

Scopes come from rows through `scope_for_principal`, the one legal way.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.auth.principal import Principal
from oc8.authz.authority import Authority
from oc8.authz.flow_access import (
    flow_department,
    flow_departments,
    flow_manage_departments,
    may_manage_flow,
    may_manage_flow_anywhere,
    may_manage_flow_triggers,
    may_view_flow,
    viewable_flow_departments,
)
from oc8.authz.permissions import SEAT_APPROVER, SEAT_VIEWER, permissions_for
from oc8.authz.scope import DepartmentScope, scope_for_principal, subject_uuid_for
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _authority(*granted: str, role: str | None = None) -> Authority:
    tenant_wide = permissions_for(role) if role is not None else frozenset(granted)
    return Authority(tenant_wide=tenant_wide, unrestricted=False, decides_everywhere=False)


async def _department(db: Any, tenant: uuid.UUID, name: str) -> uuid.UUID:
    row = m.Department(tenant_id=tenant, name=name)
    db.add(row)
    await db.flush()
    return row.id


async def _scope(
    db: Any,
    tenant: uuid.UUID,
    seats: dict[uuid.UUID, dict[str, Any]],
    *,
    subject: str = "anna",
) -> DepartmentScope:
    member = m.OrgMember(tenant_id=tenant, subject=subject, subject_uuid=subject_uuid_for(subject))
    db.add(member)
    await db.flush()
    for department_id, seat in seats.items():
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=member.id,
                department_id=department_id,
                seat_role=seat.get("seat_role", SEAT_VIEWER),
                agent_manage=seat.get("agent_manage", False),
                flow_manage=seat.get("flow_manage", False),
            )
        )
    await db.flush()
    _member, scope = await scope_for_principal(
        db, Principal(subject=subject, tenant_id=tenant, role="member", kind="operator")
    )
    return scope


async def test_a_flow_manage_seat_manages_its_department_only(
    app_session: AppSessionFactory,
) -> None:
    """Review focus 1, at the rule: Vertrieb's toggle holder manages Vertrieb's
    flows and no other department's, and never a flow without an owner."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        purchasing = await _department(db, tenant, "Einkauf")
        scope = await _scope(db, tenant, {sales: {"flow_manage": True}})
    authority = _authority(role="member")

    assert scope.flow_manage_departments == {sales}
    assert flow_manage_departments(authority, scope) == {sales}
    assert may_manage_flow(authority, scope, sales)
    assert not may_manage_flow(authority, scope, purchasing)
    assert not may_manage_flow(authority, scope, None)
    assert may_manage_flow_anywhere(authority, scope)
    assert may_manage_flow_triggers(authority, scope, sales)
    assert not may_manage_flow_triggers(authority, scope, purchasing)
    assert may_view_flow(authority, scope, sales)
    assert not may_view_flow(authority, scope, purchasing)
    assert not may_view_flow(authority, scope, None)


async def test_a_seat_without_the_toggle_sees_but_does_not_manage(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        purchasing = await _department(db, tenant, "Einkauf")
        scope = await _scope(
            db,
            tenant,
            {sales: {"seat_role": SEAT_APPROVER}, purchasing: {"agent_manage": True}},
        )
    authority = _authority(role="member")

    assert scope.flow_manage_departments == frozenset()
    assert not may_manage_flow(authority, scope, sales)
    assert not may_manage_flow(authority, scope, purchasing), "agent_manage is not flow_manage"
    assert not may_manage_flow_anywhere(authority, scope)
    assert may_view_flow(authority, scope, sales)
    assert may_view_flow(authority, scope, purchasing)
    assert viewable_flow_departments(authority, scope) == {sales, purchasing}


async def test_flow_manage_does_not_imply_agent_manage(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        scope = await _scope(db, tenant, {sales: {"flow_manage": True}})
    assert scope.agent_manage_departments == frozenset()
    assert not scope.may_manage_agents(sales)
    assert sales in scope.viewable, "flow_manage is a structural subset of viewable"


async def test_tenant_wide_holders_manage_and_see_everything(
    app_session: AppSessionFactory,
) -> None:
    """Review focus 4 and 5: an org_admin keeps every flow, a flow without an
    owner included, and needs no seat for it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        scope = await _scope(db, tenant, {})
    for role in ("org_admin", "dept_manager"):
        authority = _authority(role=role)
        assert may_manage_flow(authority, scope, sales), role
        assert may_manage_flow(authority, scope, None), role
        assert may_manage_flow_anywhere(authority, scope), role
        assert may_manage_flow_triggers(authority, scope, None), role
        assert may_view_flow(authority, scope, None), role
        assert flow_manage_departments(authority, scope) is None, role
        assert viewable_flow_departments(authority, scope) is None, role


async def test_flow_view_alone_sees_everything_and_manages_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        scope = await _scope(db, tenant, {})
    authority = _authority(role="operator")
    assert may_view_flow(authority, scope, sales)
    assert may_view_flow(authority, scope, None)
    assert viewable_flow_departments(authority, scope) is None
    assert not may_manage_flow(authority, scope, sales)
    assert not may_manage_flow_anywhere(authority, scope)


async def test_triggers_need_both_tenant_wide_permissions_or_the_toggle(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        scope = await _scope(db, tenant, {})
    assert not may_manage_flow_triggers(_authority("flow:manage"), scope, sales)
    assert not may_manage_flow_triggers(_authority("trigger:manage"), scope, sales)
    assert may_manage_flow_triggers(_authority("flow:manage", "trigger:manage"), scope, sales)


async def test_a_revoked_seat_or_archived_department_carries_no_toggle(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        closed = await _department(db, tenant, "Alt")
        archived = await db.get(m.Department, closed)
        assert archived is not None
        archived.deleted_at = archived.created_at
        scope = await _scope(
            db, tenant, {sales: {"flow_manage": True}, closed: {"flow_manage": True}}
        )
        seat = (
            await db.execute(
                m.OrgMemberDepartment.__table__.select().where(
                    m.OrgMemberDepartment.department_id == sales
                )
            )
        ).first()
        assert seat is not None
        row = await db.get(m.OrgMemberDepartment, seat.id)
        assert row is not None
        row.revoked_at = row.created_at
        await db.flush()
        _member, after = await scope_for_principal(
            db, Principal(subject="anna", tenant_id=tenant, role="member", kind="operator")
        )
    assert scope.flow_manage_departments == {sales}
    assert after.flow_manage_departments == frozenset()


async def test_a_flow_belongs_to_its_current_versions_department(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        owned = m.Flow(tenant_id=tenant, name="owned")
        empty = m.Flow(tenant_id=tenant, name="empty")
        unowned = m.Flow(tenant_id=tenant, name="unowned")
        db.add_all([owned, empty, unowned])
        await db.flush()
        for flow, department in ((owned, sales), (unowned, None)):
            version = m.FlowVersion(
                tenant_id=tenant,
                flow_id=flow.id,
                semver="1.0.0",
                spec={},
                artifact_hash=b"\x00",
                department_id=department,
            )
            db.add(version)
            await db.flush()
            flow.current_version_id = version.id
        await db.flush()

        assert await flow_department(db, owned) == sales
        assert await flow_department(db, empty) is None
        assert await flow_department(db, unowned) is None
        assert await flow_departments(db, [owned, empty, unowned]) == {
            owned.id: sales,
            empty.id: None,
            unowned.id: None,
        }


async def test_an_auditor_scope_sees_no_flow_without_flow_view(
    app_session: AppSessionFactory,
) -> None:
    """`approval:view_any` makes a scope unrestricted for APPROVALS; it says
    nothing about flows. Without `flow:view` tenant-wide, only a seat in the
    owning department shows a flow, and an ownerless flow never."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        purchasing = await _department(db, tenant, "Einkauf")
        member = m.OrgMember(
            tenant_id=tenant, subject="audit", subject_uuid=subject_uuid_for("audit")
        )
        db.add(member)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant, member_id=member.id, department_id=sales, seat_role=SEAT_VIEWER
            )
        )
        await db.flush()
        _member, scope = await scope_for_principal(
            db, Principal(subject="audit", tenant_id=tenant, role="auditor", kind="operator")
        )
    assert scope.is_unrestricted
    authority = _authority("approval:view_any")
    assert may_view_flow(authority, scope, sales)
    assert not may_view_flow(authority, scope, purchasing)
    assert not may_view_flow(authority, scope, None)
    assert viewable_flow_departments(authority, scope) == {sales}


async def test_an_all_departments_scope_sees_no_flow_without_flow_view(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = await _department(db, tenant, "Vertrieb")
        member = m.OrgMember(
            tenant_id=tenant,
            subject="ceo",
            subject_uuid=subject_uuid_for("ceo"),
            all_departments=True,
        )
        db.add(member)
        await db.flush()
        _member, scope = await scope_for_principal(
            db, Principal(subject="ceo", tenant_id=tenant, role="member", kind="operator")
        )
    assert scope.is_unrestricted
    authority = _authority(role="member")
    assert not may_view_flow(authority, scope, sales)
    assert not may_view_flow(authority, scope, None)
    assert viewable_flow_departments(authority, scope) == frozenset()


# ------------------------------------------------------------------ flow:view is not delegatable


async def test_flow_view_cannot_be_put_in_a_tenant_defined_role() -> None:
    """A flow's sight comes from a seat in its department; a tenant-defined
    role holding `flow:view` would be a tenant-wide box nothing narrows."""
    from oc8.authz.permissions import (
        DELEGATABLE_PERMISSIONS,
        FLOW,
        NOT_YET_DELEGATABLE,
        VIEW,
        perm,
    )
    from oc8.roles.service import RoleRefused, validated_permissions

    flow_view = perm(FLOW, VIEW)
    assert flow_view not in DELEGATABLE_PERMISSIONS
    assert "seat in its department" in NOT_YET_DELEGATABLE[flow_view]
    with pytest.raises(RoleRefused) as refused:
        validated_permissions([flow_view])
    assert refused.value.status_code == 422


async def test_a_stored_custom_role_holding_flow_view_grants_no_flow(
    app_session: AppSessionFactory,
) -> None:
    """A role saved while `flow:view` was delegatable keeps its row, inert at
    resolve time (`authz.authority`): its holder sees no flow tenant-wide,
    neither through the flow helpers nor the Copilot's `may_view_flows`."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.permissions import FLOW, VIEW, perm
    from oc8.copilot.solutions import may_view_flows

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        einkauf = await _department(db, tenant, "Einkauf")
        role = m.Role(tenant_id=tenant, name="Flow-Leser", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=perm(FLOW, VIEW)))
        member = m.OrgMember(
            tenant_id=tenant, subject="bert", subject_uuid=subject_uuid_for("bert"), role_id=role.id
        )
        db.add(member)
        await db.flush()
        authority = await authority_for_member(db, member)
        scope = await _scope(db, tenant, {}, subject="carl")
    assert perm(FLOW, VIEW) not in authority.tenant_wide
    assert not may_view_flows(authority)
    assert not may_view_flow(authority, scope, einkauf)
    assert not may_view_flow(authority, scope, None)
    # A built-in role still sees every flow.
    operator = _authority(role="operator")
    assert may_view_flows(operator) and may_view_flow(operator, scope, None)
