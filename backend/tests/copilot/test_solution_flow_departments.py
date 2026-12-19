"""A Copilot solution's flow part by the flow's owning department.

The flow part needs what publishing it would need (`flow_access`): management
rights in the draft spec's owning department `D` and, for an edit, in the
department owning the flow now. A seat whose `flow_manage` toggle is on in
Vertrieb gets a Vertrieb flow -- and its triggers -- through the Copilot, and
is refused for Einkauf's, also when an edit would move Einkauf's flow over.
"""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import Principal
from oc8.authz.permissions import RUN_START, SEAT_VIEWER
from oc8.authz.scope import AgentActor, scope_for_member
from oc8.copilot.solution_tools import solution_options_text
from oc8.copilot.solution_triggers import create_draft_triggers
from oc8.copilot.solutions import (
    SolutionInvalid,
    apply_solution,
    create_solution_proposal,
    flow_draft,
)
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import builder_office
from tests.copilot.helpers import Seat, copilot_seat

pytestmark = pytest.mark.asyncio
NOW = dt.datetime(2026, 12, 17, 9, 0, tzinfo=dt.UTC)
CRON = {"kind": "cron", "name": "Morgens", "cronExpression": "0 7 * * 1-5"}


@dataclass
class Office:
    tenant: uuid.UUID
    vertrieb: uuid.UUID
    einkauf: uuid.UUID
    vera: uuid.UUID
    veit: Seat


async def _office(db: AsyncSession, tenant: uuid.UUID) -> Office:
    """Veit: a plain member (a composed role with `run:start`) whose seat in
    Vertrieb has the flow toggle, and whose seat in Einkauf has not."""
    await builder_office(db, tenant)
    departments: dict[str, uuid.UUID] = {}
    for name in ("Vertrieb", "Einkauf"):
        row = m.Department(tenant_id=tenant, name=name)
        db.add(row)
        await db.flush()
        departments[name] = row.id
    vera = m.Agent(
        tenant_id=tenant, department_id=departments["Vertrieb"], name="Vera", status="idle"
    )
    db.add(vera)
    await db.flush()
    await publish_version(db, vera, origin="system")
    veit = await copilot_seat(db, tenant, "veit")
    member = await db.get(m.OrgMember, veit.member_id)
    assert member is not None and member.role_id is not None
    db.add(m.RolePermission(tenant_id=tenant, role_id=member.role_id, permission=RUN_START))
    for name, toggle in (("Vertrieb", True), ("Einkauf", False)):
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=veit.member_id,
                department_id=departments[name],
                seat_role=SEAT_VIEWER,
                flow_manage=toggle,
            )
        )
    await db.flush()
    return Office(tenant, departments["Vertrieb"], departments["Einkauf"], vera.id, veit)


def _spec(office: Office, owner: uuid.UUID, version: str = "1.0.0") -> dict[str, Any]:
    return {
        "id": f"angebote-{uuid.uuid4().hex[:8]}",
        "version": version,
        "trigger": {"event": "deal.opened", "from_department_id": str(owner)},
        "stages": [
            {
                "id": "rate",
                "kind": "agent",
                "agent": {
                    "agent_id": str(office.vera),
                    "instruction": "Bewerte {{customer}}",
                    "result_fields": [{"name": "amount", "type": "number"}],
                },
            }
        ],
    }


async def _published(db: AsyncSession, office: Office, spec: dict[str, Any], owner: uuid.UUID):
    flow = m.Flow(tenant_id=office.tenant, name=spec["id"])
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=office.tenant,
        flow_id=flow.id,
        semver=spec["version"],
        spec=spec,
        artifact_hash=b"\x00" * 32,
        department_id=owner,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    await db.flush()
    return flow


def _principal(office: Office) -> Principal:
    return Principal(subject=office.veit.subject, tenant_id=office.tenant, role="member")


async def _member(db: AsyncSession, office: Office) -> m.OrgMember:
    member = await db.get(m.OrgMember, office.veit.member_id)
    assert member is not None
    return member


async def _propose(db: AsyncSession, office: Office, flow: dict[str, Any]):
    return await create_solution_proposal(
        db,
        principal=_principal(office),
        member=await _member(db, office),
        session_id=office.veit.session_id,
        payload={"summary": "Angebote", "flow": flow},
        now=NOW,
    )


async def _apply(db: AsyncSession, office: Office, proposal_id: uuid.UUID) -> dict[str, Any]:
    return await apply_solution(
        db,
        principal=_principal(office),
        member=await _member(db, office),
        proposal_id=proposal_id,
        include=None,
        now=NOW,
    )


def _flow_verdict(proposal: Any) -> dict[str, Any]:
    return next(v for v in proposal.result["verdicts"] if v["key"] == "flow")


async def test_a_vertrieb_toggle_holder_gets_a_vertrieb_flow_with_its_trigger(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        spec = _spec(office, office.vertrieb)
        proposal = await _propose(db, office, {"spec": spec, "triggers": [CRON]})
        verdict = _flow_verdict(proposal)
        assert verdict["allowed"] is True and verdict["needs"] is None
        assert proposal.result["flowTriggerRefusals"] == [None]

        outcome = await _apply(db, office, proposal.id)
        assert outcome["skipped"] == []
        assert [t["status"] for t in outcome["triggers"]] == ["on_publish"]
        draft = flow_draft(proposal)
        assert draft is not None and len(draft["triggers"]) == 1

        # Its first publish creates the trigger, switched off, as Veit's.
        flow = await _published(db, office, draft["spec"], office.vertrieb)
        created = await create_draft_triggers(
            db,
            principal=_principal(office),
            member=await _member(db, office),
            proposal_id=proposal.id,
            flow=flow,
            now=NOW + dt.timedelta(hours=1),
        )
        assert [t["status"] for t in created] == ["created"]
        (trigger,) = (
            (await db.execute(select(m.Trigger).where(m.Trigger.flow_id == flow.id)))
            .scalars()
            .all()
        )
        assert trigger.created_by_member_id == office.veit.member_id and not trigger.enabled


async def test_the_same_holder_is_refused_for_einkauf(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        proposal = await _propose(
            db, office, {"spec": _spec(office, office.einkauf), "triggers": [CRON]}
        )
        verdict = _flow_verdict(proposal)
        assert verdict["allowed"] is False
        assert verdict["needs"] == "flow:manage"
        assert verdict["departmentId"] == str(office.einkauf)
        assert verdict["message"] == "needs someone with flow:manage in Einkauf"

        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "nothing_to_apply"
        assert flow_draft(proposal) is None


async def test_an_edit_that_moves_the_flow_needs_the_old_department_too(
    app_session: AppSessionFactory,
) -> None:
    """Einkauf's flow, re-owned by Vertrieb in the draft: publishing the move
    needs the toggle in Einkauf as well, which Veit lacks. Editing a Vertrieb
    flow in place passes."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        theirs = await _published(db, office, _spec(office, office.einkauf), office.einkauf)
        moved = {**_spec(office, office.vertrieb, "1.1.0"), "id": theirs.name}
        proposal = await _propose(db, office, {"spec": moved, "flowId": str(theirs.id)})
        verdict = _flow_verdict(proposal)
        assert verdict["allowed"] is False
        assert verdict["departmentId"] == str(office.einkauf)
        assert verdict["message"] == "needs someone with flow:manage in Einkauf"

        ours = await _published(db, office, _spec(office, office.vertrieb), office.vertrieb)
        kept = {**_spec(office, office.vertrieb, "1.1.0"), "id": ours.name}
        proposal = await _propose(db, office, {"spec": kept, "flowId": str(ours.id)})
        assert _flow_verdict(proposal)["allowed"] is True


async def test_an_edit_of_a_flow_the_holder_cannot_see_is_refused(
    app_session: AppSessionFactory,
) -> None:
    """A flow owned by a department Veit holds no seat in, or by none: he may
    not see it, so he may not propose an edit of it (`flow_not_visible`)."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        elsewhere = m.Department(tenant_id=tenant, name="Lager")
        db.add(elsewhere)
        await db.flush()
        for owner in (elsewhere.id, None):
            hidden = await _published(db, office, _spec(office, elsewhere.id), owner)
            edit = {**_spec(office, office.vertrieb, "1.1.0"), "id": hidden.name}
            with pytest.raises(SolutionInvalid) as caught:
                await _propose(db, office, {"spec": edit, "flowId": str(hidden.id)})
            assert [i.code for i in caught.value.issues] == ["flow_not_visible"]


async def test_solution_options_lists_only_the_flows_the_holder_sees(
    app_session: AppSessionFactory,
) -> None:
    """Section flows: Vertrieb's flow (may change: yes) and Einkauf's (seen
    through the seat, may change: no); neither a flow of a department without
    his seat nor one with no owner. One flow's spec only for a flow he sees."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        lager = m.Department(tenant_id=tenant, name="Lager")
        db.add(lager)
        await db.flush()
        ours = await _published(db, office, _spec(office, office.vertrieb), office.vertrieb)
        theirs = await _published(db, office, _spec(office, office.einkauf), office.einkauf)
        hidden = await _published(db, office, _spec(office, lager.id), lager.id)
        ownerless = await _published(db, office, _spec(office, lager.id), None)
        member = await _member(db, office)
        actor = AgentActor(
            member=member,
            scope=await scope_for_member(db, member, token_role="member"),
        )

        async def options(**kwargs: Any) -> str:
            return await solution_options_text(
                db, tenant_id=tenant, actor=actor, token_role="member", **kwargs
            )

        listing = await options(section="flows")
        lines = {
            flow.id: next((row for row in listing.splitlines() if str(flow.id) in row), None)
            for flow in (ours, theirs, hidden, ownerless)
        }
        assert lines[ours.id] is not None and lines[ours.id].endswith("may change: yes")
        assert lines[theirs.id] is not None and lines[theirs.id].endswith("may change: no")
        assert lines[hidden.id] is None and lines[ownerless.id] is None

        assert '"rate"' in await options(section="flows", flow_id=ours.id)
        assert "may not change it" in await options(section="flows", flow_id=theirs.id)
        for flow in (hidden, ownerless):
            assert (await options(section="flows", flow_id=flow.id)).startswith("ERROR: no such")

        sources = await options(section="triggers")
        assert str(ours.id) in sources and str(theirs.id) in sources
        assert str(hidden.id) not in sources and str(ownerless.id) not in sources
        assert "only on flows of the departments where they manage flows" in sources


async def test_a_tenant_wide_flow_manager_without_trigger_rights_is_told_where_triggers_go(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`flow:manage` tenant-wide without `trigger:manage` changes every flow
    but sets triggers only where a seat has the flow toggle: the triggers
    section says so and names that department, instead of saying nothing."""
    from dataclasses import replace

    from oc8.copilot import solution_tools

    real = solution_tools.authority_for_member

    async def flow_manager(*args: Any, **kwargs: Any) -> Any:
        authority = await real(*args, **kwargs)
        return replace(
            authority,
            tenant_wide=(authority.tenant_wide | {"flow:manage"}) - {"trigger:manage"},
        )

    monkeypatch.setattr(solution_tools, "authority_for_member", flow_manager)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await _office(db, tenant)
        member = await _member(db, office)
        actor = AgentActor(
            member=member,
            scope=await scope_for_member(db, member, token_role="member"),
        )
        sources = await solution_options_text(
            db, tenant_id=tenant, actor=actor, token_role="member", section="triggers"
        )
        assert "triggers only on flows owned by" in sources, sources
        assert "Vertrieb" in sources and "Einkauf" not in sources, sources
