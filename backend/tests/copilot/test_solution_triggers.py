"""A solution's flow triggers (`oc8.copilot.solution_triggers`): proposed with
the flow part, checked by the trigger API's own rules, and created switched
off -- at once for an edit of a published flow, on the first publish of the
draft for a new one. A trigger that cannot be created refuses only itself."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, cast

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.authority import Authority
from oc8.authz.permissions import FLOW, MANAGE, RUN_START, TRIGGER, VIEW, perm, role_kind
from oc8.authz.scope import DepartmentScope
from oc8.automation.catalogue import AutomationEventDescriptor
from oc8.copilot.solution_triggers import (
    create_draft_triggers,
    missing_permissions,
    spec_department,
)
from oc8.copilot.solutions import flow_draft
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office
from tests.copilot.test_solutions import (
    NOW,
    _agent_named,
    _agent_part,
    _agent_stage,
    _apply,
    _existing_agent,
    _member,
    _principal,
    _propose,
    _spec,
)

pytestmark = pytest.mark.asyncio

#: A capa event no login stands behind (pushed, not polled).
CAPA_EVENT = AutomationEventDescriptor(source="testcapa", type="thing.happened", label="Thing")


@pytest.fixture(autouse=True)
def _capa_event(monkeypatch: pytest.MonkeyPatch) -> None:
    from oc8.automation import catalogue

    real = catalogue.list_installed_automation_events

    async def with_capa(db: AsyncSession) -> list[AutomationEventDescriptor]:
        return [*await real(db), CAPA_EVENT]

    monkeypatch.setattr(catalogue, "list_installed_automation_events", with_capa)


async def _admin_role(db: AsyncSession, office: BuilderOffice) -> None:
    """The admin holds org_admin as an assigned role: a trigger starts its
    flow with the creator's stored role, never a token's."""
    role = await db.scalar(
        select(m.Role).where(m.Role.tenant_id == office.tenant, m.Role.name == "org_admin")
    )
    if role is None:
        role = m.Role(
            tenant_id=office.tenant, name="org_admin", builtin=True, kind=role_kind("org_admin")
        )
        db.add(role)
        await db.flush()
    member = await _member(db, office.admin)
    member.role_id = role.id
    await db.flush()


async def _published_flow(db: AsyncSession, office: BuilderOffice, spec: dict[str, Any]) -> m.Flow:
    flow = m.Flow(tenant_id=office.tenant, name=spec["id"])
    db.add(flow)
    await db.flush()
    version = m.FlowVersion(
        tenant_id=office.tenant,
        flow_id=flow.id,
        semver=spec["version"],
        spec=spec,
        artifact_hash=b"\x00" * 32,
        # As publishing records it: the spec's owning department.
        department_id=spec_department(spec),
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    await db.flush()
    return flow


async def _triggers(db: AsyncSession, flow_id: uuid.UUID) -> list[m.Trigger]:
    return list(
        (await db.execute(select(m.Trigger).where(m.Trigger.flow_id == flow_id))).scalars().all()
    )


CRON = {"kind": "cron", "name": "Morgens", "cronExpression": "0 7 * * 1-5"}


async def test_an_edit_of_a_published_flow_creates_its_triggers_switched_off(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        flow = await _published_flow(db, office, spec)
        edit = {**spec, "version": "1.1.0"}
        proposal = await _propose(
            db,
            office,
            {
                "summary": "Jeden Morgen bewerten",
                "flow": {
                    "spec": edit,
                    "flowId": str(flow.id),
                    "triggers": [
                        CRON,
                        {
                            "kind": "agent_run.finished",
                            "eventConfig": {"source_agent_id": str(rater.id)},
                        },
                    ],
                },
            },
        )
        assert proposal.result["flowTriggerRefusals"] == [None, None]
        outcome = await _apply(db, office, proposal.id)
        made = await _triggers(db, flow.id)
        assert len(made) == 2
        assert all(not t.enabled for t in made)
        assert {t.created_by_member_id for t in made} == {office.admin.member_id}
        cron = next(t for t in made if t.kind == "cron")
        assert cron.name == "Morgens" and cron.cron_expression == "0 7 * * 1-5"
        finished = next(t for t in made if t.kind == "event")
        assert (finished.event_source, finished.event_type) == ("core", "agent_run.finished")
        assert [t["status"] for t in outcome["triggers"]] == ["created", "created"]
        draft = flow_draft(proposal)
        assert draft is not None and not draft.get("triggers")


async def test_a_new_flows_triggers_wait_for_its_first_publish(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        proposal = await _propose(
            db,
            office,
            {
                "summary": "Bewerten",
                "flow": {"spec": spec, "triggers": [CRON, {"kind": "webhook"}]},
            },
        )
        outcome = await _apply(db, office, proposal.id)
        assert [t["status"] for t in outcome["triggers"]] == ["on_publish", "on_publish"]
        draft = flow_draft(proposal)
        assert draft is not None and len(draft["triggers"]) == 2
        assert await db.scalar(select(m.Trigger).where(m.Trigger.flow_id.is_not(None))) is None

        flow = await _published_flow(db, office, spec)
        member = await _member(db, office.admin)
        principal = _principal(office, office.admin, "org_admin")
        created = await create_draft_triggers(
            db, principal=principal, member=member, proposal_id=proposal.id, flow=flow, now=NOW
        )
        assert [t["status"] for t in created] == ["created", "created"]
        made = await _triggers(db, flow.id)
        assert sorted(t.kind for t in made) == ["cron", "webhook"]
        assert all(not t.enabled for t in made)
        # Created once: a second publish of the draft adds none.
        again = await create_draft_triggers(
            db, principal=principal, member=member, proposal_id=proposal.id, flow=flow, now=NOW
        )
        assert again == []
        assert len(await _triggers(db, flow.id)) == 2
        statuses = [t["status"] for t in proposal.result["applied"]["triggers"]]
        assert statuses == ["created", "created"]


async def test_an_invalid_trigger_refuses_only_itself(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        flow = await _published_flow(db, office, spec)
        proposal = await _propose(
            db,
            office,
            {
                "summary": "Bewerten",
                "flow": {
                    "spec": {**spec, "version": "1.1.0"},
                    "flowId": str(flow.id),
                    "triggers": [
                        {"kind": "cron", "cronExpression": "jeden Morgen"},
                        CRON,
                        {"kind": "webhook", "startData": {"map": {"__x": "$.event.a"}}},
                        {"kind": "cron", "cronExpression": "0 7 * * *", "agentId": str(rater.id)},
                        {
                            "kind": "event",
                            "eventSource": "testcapa",
                            "eventType": "thing.happened",
                            "agentId": str(uuid.uuid4()),
                        },
                    ],
                },
            },
        )
        refusals = proposal.result["flowTriggerRefusals"]
        assert refusals[0] is not None and "cron" in refusals[0]
        assert refusals[1] is None
        assert refusals[2] is not None and "reserved" in refusals[2]
        assert refusals[3] is not None and "only an event" in refusals[3]
        assert refusals[4] is not None and "listening agent" in refusals[4]
        outcome = await _apply(db, office, proposal.id)
        assert [t["status"] for t in outcome["triggers"]] == [
            "refused",
            "created",
            "refused",
            "refused",
            "refused",
        ]
        assert outcome["triggers"][0]["reason"] == refusals[0]
        assert [t.name for t in await _triggers(db, flow.id)] == ["Morgens"]
        assert flow_draft(proposal) is not None


async def test_a_token_only_creator_cannot_have_triggers(app_session: AppSessionFactory) -> None:
    """Without an assigned role a trigger could never start the flow: the
    trigger is refused with that reason, the flow still applies."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        proposal = await _propose(
            db, office, {"summary": "B", "flow": {"spec": spec, "triggers": [CRON]}}
        )
        (refusal,) = proposal.result["flowTriggerRefusals"]
        assert refusal is not None and "assigned role" in refusal
        outcome = await _apply(db, office, proposal.id)
        assert outcome["flowDraftId"] == str(proposal.id)
        assert outcome["triggers"][0]["status"] == "refused"


def test_triggers_need_trigger_and_flow_manage_tenant_wide() -> None:
    """As the trigger routes ask: both rights, tenant-wide -- or the flow
    toggle in the flow's department (`test_solution_flow_departments`)."""
    held = frozenset({perm(FLOW, MANAGE), perm(FLOW, VIEW), RUN_START})
    nowhere = cast(DepartmentScope, _NoSeats())
    owner = [uuid.uuid4()]
    assert missing_permissions(_authority(held), nowhere, owner) == "trigger:manage"
    assert (
        missing_permissions(_authority(frozenset()), nowhere, owner)
        == "trigger:manage, flow:manage"
    )
    assert missing_permissions(_authority(held | {perm(TRIGGER, MANAGE)}), nowhere, owner) is None
    assert missing_permissions(_authority(held | {perm(TRIGGER, MANAGE)}), nowhere, [None]) is None


class _NoSeats:
    """A scope with no flow seat: what `may_manage_flow_triggers` reads."""

    flow_manage_departments: frozenset[uuid.UUID] = frozenset()


def _authority(granted: frozenset[str]) -> Authority:
    return Authority(tenant_wide=granted, unrestricted=False, decides_everywhere=False, member=None)


async def test_without_the_rights_no_trigger_is_created(app_session: AppSessionFactory) -> None:
    """The lead may not write flows or triggers: the flow is skipped with what
    it needs, and its triggers with it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        lead = await _member(db, office.lead)
        assert lead.role_id is not None
        for permission in (perm(FLOW, VIEW), RUN_START):
            db.add(m.RolePermission(tenant_id=tenant, role_id=lead.role_id, permission=permission))
        await db.flush()
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        flow = await _published_flow(db, office, spec)
        proposal = await _propose(
            db,
            office,
            {
                "summary": "B",
                "agentChanges": [
                    {
                        "key": "mission",
                        "operation": {
                            "type": "agent.mission.set",
                            "agentId": str(rater.id),
                            "mission": "Bewertet jede Anfrage.",
                        },
                    }
                ],
                "flow": {
                    "spec": {**spec, "version": "1.1.0"},
                    "flowId": str(flow.id),
                    "triggers": [CRON],
                },
            },
            seat=office.lead,
            role="member",
        )
        outcome = await _apply(db, office, proposal.id, seat=office.lead, role="member")
        skipped = {s["part"]: s for s in outcome["skipped"]}
        assert skipped["flow"]["needs"] == "flow:manage"
        assert "triggers" not in outcome
        assert await _triggers(db, flow.id) == []


async def test_a_new_listening_agent_resolves_on_publish(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        listen = {
            "kind": "event",
            "name": "Wenn etwas passiert",
            "eventSource": "testcapa",
            "eventType": "thing.happened",
            "agentId": "new:sorter",
            "startData": {"map": {"betreff": "$.event.subject"}},
        }
        stray = {**listen, "agentId": "new:nobody"}
        proposal = await _propose(
            db,
            office,
            {
                "summary": "Sortieren",
                "agents": [_agent_part(office, "sorter", str(office.department_id), "Sortierer")],
                "flow": {
                    "spec": _spec(office, _agent_stage("sort", "new:sorter")),
                    "triggers": [listen, stray],
                },
            },
        )
        refusals = proposal.result["flowTriggerRefusals"]
        assert refusals[0] is None
        assert refusals[1] is not None and "new:nobody" in refusals[1]
        await _apply(db, office, proposal.id)
        sorter = await _agent_named(db, tenant, "Sortierer")
        assert sorter is not None
        draft = flow_draft(proposal)
        assert draft is not None
        (pending,) = draft["triggers"]
        assert pending["agentId"] == str(sorter.id)

        flow = await _published_flow(db, office, draft["spec"])
        created = await create_draft_triggers(
            db,
            principal=_principal(office, office.admin, "org_admin"),
            member=await _member(db, office.admin),
            proposal_id=proposal.id,
            flow=flow,
            now=NOW + dt.timedelta(hours=1),
        )
        assert [t["status"] for t in created] == ["created"]
        (trigger,) = await _triggers(db, flow.id)
        assert trigger.agent_id == sorter.id and not trigger.enabled
        assert trigger.event_config == {"startData": {"map": {"betreff": "$.event.subject"}}}


async def _waiting_draft(
    db: AsyncSession, office: BuilderOffice, *, edit_of: m.Flow | None = None
) -> tuple[uuid.UUID, dict[str, Any]]:
    """An applied solution whose draft waits with one cron trigger: a new
    flow, or (`edit_of`) an edit whose listener-free trigger still waits
    because its flow is not published."""
    rater = await _existing_agent(db, office, f"Bewerter {uuid.uuid4().hex[:4]}")
    spec = _spec(office, _agent_stage("rate", str(rater.id)))
    flow_part: dict[str, Any] = {"spec": spec, "triggers": [CRON]}
    if edit_of is not None:
        flow_part["flowId"] = str(edit_of.id)
    proposal = await _propose(db, office, {"summary": "B", "flow": flow_part})
    await _apply(db, office, proposal.id)
    draft = flow_draft(proposal)
    assert draft is not None and len(draft["triggers"]) == 1
    return proposal.id, spec


async def test_a_draft_creates_triggers_only_for_its_owner(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        proposal_id, spec = await _waiting_draft(db, office)
        flow = await _published_flow(db, office, spec)
        created = await create_draft_triggers(
            db,
            principal=_principal(office, office.lead, "org_admin"),
            member=await _member(db, office.lead),
            proposal_id=proposal_id,
            flow=flow,
            now=NOW,
        )
        assert created == []
        assert await _triggers(db, flow.id) == []


async def test_an_expired_draft_creates_no_trigger_and_says_why(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        proposal_id, spec = await _waiting_draft(db, office)
        flow = await _published_flow(db, office, spec)
        created = await create_draft_triggers(
            db,
            principal=_principal(office, office.admin, "org_admin"),
            member=await _member(db, office.admin),
            proposal_id=proposal_id,
            flow=flow,
            now=NOW + dt.timedelta(days=8),
        )
        assert [t["status"] for t in created] == ["skipped"]
        assert "expired" in created[0]["reason"]
        assert await _triggers(db, flow.id) == []


async def test_an_edit_draft_published_onto_another_flow_creates_no_trigger(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        # Flow A, not published yet: the edit's trigger waits for its publish.
        flow_a = m.Flow(tenant_id=tenant, name=f"a-{uuid.uuid4().hex[:6]}")
        db.add(flow_a)
        await db.flush()
        proposal_id, spec = await _waiting_draft(db, office, edit_of=flow_a)
        flow_b = await _published_flow(db, office, {**spec, "id": f"b-{uuid.uuid4().hex[:6]}"})
        created = await create_draft_triggers(
            db,
            principal=_principal(office, office.admin, "org_admin"),
            member=await _member(db, office.admin),
            proposal_id=proposal_id,
            flow=flow_b,
            now=NOW,
        )
        assert [t["status"] for t in created] == ["skipped"]
        assert "another flow" in created[0]["reason"]
        assert await _triggers(db, flow_b.id) == []
        assert await _triggers(db, flow_a.id) == []
