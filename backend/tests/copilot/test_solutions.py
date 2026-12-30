"""Copilot solution proposals (`oc8.copilot.solutions`): new departments, new
agents, changes to existing agents and a flow draft, proposed together and
applied by the person in one transaction -- each part only when the person may
apply it, placeholder refs resolved and the flow validated again with real ids."""

from __future__ import annotations

import datetime as dt
import json
import random
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import Principal
from oc8.authz.permissions import (
    AGENT_VERSION_PUBLISH,
    FLOW,
    MANAGE,
    RUN_START,
    SEAT_VIEWER,
    TRIGGER,
    perm,
)
from oc8.collab.flow_validation import validate_flow_spec
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.solutions import (
    MAX_AGENT_PARTS,
    MAX_FLOW_STAGES,
    SOLUTION_KIND,
    SolutionInvalid,
    apply_solution,
    create_solution_proposal,
    flow_draft,
)
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import (
    BuilderOffice,
    builder_office,
    invoice_checker_ops,
    propose_as_admin,
)
from tests.copilot.helpers import Seat

pytestmark = pytest.mark.asyncio
NOW = dt.datetime(2026, 12, 14, 9, 0, tzinfo=dt.UTC)


def _principal(office: BuilderOffice, seat: Seat, role: str) -> Principal:
    return Principal(subject=seat.subject, tenant_id=office.tenant, role=role)


async def _member(db: AsyncSession, seat: Seat) -> m.OrgMember:
    member = await db.get(m.OrgMember, seat.member_id)
    assert member is not None
    return member


def _agent_ops(office: BuilderOffice, name: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "agent.create",
            "ref": "$new",
            "name": name,
            "roleTitle": "Angebote",
            "mission": "Schreibt Angebote aus neuen Anfragen.",
        },
        {"type": "agent.model.switch", "agentRef": "$new", "modelConfigId": str(office.model_id)},
    ]


def _agent_part(office: BuilderOffice, key: str, department: str, name: str) -> dict[str, Any]:
    return {"key": key, "department": department, "operations": _agent_ops(office, name)}


def _agent_stage(stage_id: str, agent_ref: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": agent_ref,
            "instruction": "Bearbeite {{customer}}",
            "result_fields": [{"name": "amount", "type": "number"}],
        },
        **extra,
    }


def _approval_stage(stage_id: str, department: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": str(department), "title": "Freigabe {{customer}}"},
        **extra,
    }


def _spec(office: BuilderOffice, *stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"angebote-{uuid.uuid4().hex[:8]}",
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(office.department_id)},
        "stages": list(stages),
    }


async def _grant(db: AsyncSession, office: BuilderOffice, seat: Seat, *permissions: str) -> None:
    """Add permissions to the seat's assigned role."""
    member = await _member(db, seat)
    assert member.role_id is not None
    for permission in permissions:
        db.add(
            m.RolePermission(tenant_id=office.tenant, role_id=member.role_id, permission=permission)
        )
    await db.flush()


async def _existing_agent(db: AsyncSession, office: BuilderOffice, name: str) -> m.Agent:
    agent = m.Agent(
        tenant_id=office.tenant, department_id=office.department_id, name=name, status="idle"
    )
    db.add(agent)
    await db.flush()
    await publish_version(db, agent, origin="system")
    return agent


async def _propose(
    db: AsyncSession,
    office: BuilderOffice,
    payload: dict[str, Any],
    *,
    seat: Seat | None = None,
    role: str = "org_admin",
    now: dt.datetime = NOW,
) -> CopilotProposal:
    seat = seat or office.admin
    return await create_solution_proposal(
        db,
        principal=_principal(office, seat, role),
        member=await _member(db, seat),
        session_id=seat.session_id,
        payload=payload,
        now=now,
    )


async def _apply(
    db: AsyncSession,
    office: BuilderOffice,
    proposal_id: uuid.UUID,
    *,
    seat: Seat | None = None,
    role: str = "org_admin",
    include: list[str] | None = None,
    now: dt.datetime = NOW,
) -> dict[str, Any]:
    seat = seat or office.admin
    return await apply_solution(
        db,
        principal=_principal(office, seat, role),
        member=await _member(db, seat),
        proposal_id=proposal_id,
        include=include,
        now=now,
    )


async def _agent_named(db: AsyncSession, tenant: uuid.UUID, name: str) -> m.Agent | None:
    return (
        await db.execute(
            select(m.Agent).where(
                m.Agent.tenant_id == tenant, m.Agent.name == name, m.Agent.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()


async def _department_named(db: AsyncSession, tenant: uuid.UUID, name: str) -> m.Department | None:
    return (
        await db.execute(
            select(m.Department).where(m.Department.tenant_id == tenant, m.Department.name == name)
        )
    ).scalar_one_or_none()


def _no_placeholder(value: object) -> bool:
    return "new:" not in json.dumps(value) and "newdept:" not in json.dumps(value)


async def test_a_new_department_with_an_agent_and_a_flow_applies_resolved(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Angebote aus Anfragen",
            "rationale": "Zwei Rollen und eine Freigabe: ein Flow passt.",
            "departments": [{"key": "sales", "name": "Vertrieb", "goal": "Angebote"}],
            "agents": [_agent_part(office, "writer", "newdept:sales", "Angebotsschreiber")],
            "flow": {
                "spec": _spec(
                    office,
                    _agent_stage("draft", "new:writer"),
                    _approval_stage("ok", office.department_id, after="draft.completed"),
                )
            },
        }
        proposal = await _propose(db, office, payload)
        assert proposal.kind == SOLUTION_KIND and proposal.status == "draft"
        assert proposal.expires_at == NOW + dt.timedelta(days=7)
        verdicts = {v["key"]: v for v in proposal.result["verdicts"]}
        assert all(v["allowed"] for v in verdicts.values())
        assert verdicts["flow"]["dependsOn"] == ["writer"]
        assert verdicts["writer"]["dependsOn"] == ["sales"]

        outcome = await _apply(db, office, proposal.id)
        department = await _department_named(db, tenant, "Vertrieb")
        agent = await _agent_named(db, tenant, "Angebotsschreiber")
        assert department is not None and agent is not None
        assert agent.department_id == department.id
        assert outcome["created"]["departments"] == {"sales": str(department.id)}
        assert outcome["created"]["agents"] == {"writer": str(agent.id)}
        assert outcome["skipped"] == []
        assert outcome["flowDraftId"] == str(proposal.id)
        # The agent is the person's own publish, as in the builder.
        version = await db.scalar(select(m.AgentVersion).where(m.AgentVersion.agent_id == agent.id))
        assert version is not None and version.published_by == office.admin.member_id
        assert proposal.status == "applied"
        draft = flow_draft(proposal)
        assert draft is not None
        assert draft["spec"]["stages"][0]["agent"]["agent_id"] == str(agent.id)
        assert _no_placeholder(draft)
        principal = _principal(office, office.admin, "org_admin")
        member = await _member(db, office.admin)
        assert await validate_flow_spec(db, draft["spec"], principal=principal, member=member) == []


async def test_a_flow_only_solution_stores_its_draft(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        spec = _spec(office, _agent_stage("rate", str(rater.id)))
        proposal = await _propose(
            db, office, {"summary": "Bewerten", "flow": {"spec": spec, "layout": {"rate": [0, 0]}}}
        )
        outcome = await _apply(db, office, proposal.id)
        assert outcome == {
            "created": {"departments": {}, "agents": {}, "changes": []},
            "skipped": [],
            "unpublished": [],
            "flowDraftId": str(proposal.id),
        }
        draft = flow_draft(proposal)
        assert draft is not None and draft["spec"] == spec
        assert draft["layout"] == {"rate": [0, 0]}


async def test_an_agent_change_lands_as_the_persons_publish(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        proposal = await _propose(
            db,
            office,
            {
                "summary": "Bewerter bekommt eine neue Aufgabe",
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
            },
        )
        outcome = await _apply(db, office, proposal.id)
        assert outcome["created"]["changes"] == ["mission"]
        assert outcome["flowDraftId"] is None
        await db.refresh(rater)
        assert rater.mission == "Bewertet jede Anfrage."
        latest = await db.scalar(
            select(m.AgentVersion)
            .where(m.AgentVersion.agent_id == rater.id)
            .order_by(m.AgentVersion.version_no.desc())
            .limit(1)
        )
        assert latest is not None and latest.version_no == 2
        assert latest.published_by == office.admin.member_id


async def test_partial_permissions_apply_what_the_person_may(
    app_session: AppSessionFactory,
) -> None:
    """Review Focus 2: allowed to create agents in A only. A's part lands, B's
    is reported with the right it needs, and the flow running B's agent is
    flagged and not stored."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        lead = await _member(db, office.lead)
        assert lead.role_id is not None
        db.add(
            m.RolePermission(tenant_id=tenant, role_id=lead.role_id, permission=perm(FLOW, MANAGE))
        )
        db.add(m.RolePermission(tenant_id=tenant, role_id=lead.role_id, permission=RUN_START))
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=lead.id,
                department_id=office.other_department_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
        await db.flush()
        payload = {
            "summary": "Zwei Abteilungen",
            "agents": [
                _agent_part(office, "a", str(office.department_id), "Agent A"),
                _agent_part(office, "b", str(office.other_department_id), "Agent B"),
            ],
            "flow": {
                "spec": _spec(
                    office,
                    _agent_stage("one", "new:a"),
                    _agent_stage("two", "new:b", after="one.completed"),
                )
            },
        }
        proposal = await _propose(db, office, payload, seat=office.lead, role="member")
        verdicts = {v["key"]: v for v in proposal.result["verdicts"]}
        assert verdicts["a"]["allowed"] is True
        assert verdicts["b"]["allowed"] is False
        assert verdicts["b"]["needs"] == "agent:manage"
        assert verdicts["b"]["message"] == "needs someone with agent:manage in Entwicklung"
        assert verdicts["flow"]["allowed"] is False
        assert verdicts["flow"]["blockedBy"] == ["b"]

        outcome = await _apply(db, office, proposal.id, seat=office.lead, role="member")
        a = await _agent_named(db, tenant, "Agent A")
        assert a is not None and a.department_id == office.department_id
        assert await _agent_named(db, tenant, "Agent B") is None
        assert outcome["created"]["agents"] == {"a": str(a.id)}
        skipped = {s["part"]: s for s in outcome["skipped"]}
        assert skipped["b"]["needs"] == "agent:manage"
        assert skipped["b"]["departmentName"] == "Entwicklung"
        assert skipped["b"]["message"] == "needs someone with agent:manage in Entwicklung"
        assert skipped["flow"]["blockedBy"] == ["b"]
        assert outcome["flowDraftId"] is None
        assert flow_draft(proposal) is None


async def test_without_flow_manage_the_flow_is_skipped(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _grant(db, office, office.lead, RUN_START)
        payload = {
            "summary": "Ein Agent mit Flow",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:a"))},
        }
        proposal = await _propose(db, office, payload, seat=office.lead, role="member")
        outcome = await _apply(db, office, proposal.id, seat=office.lead, role="member")
        assert set(outcome["created"]["agents"]) == {"a"}
        (skipped,) = outcome["skipped"]
        assert skipped["part"] == "flow" and skipped["needs"] == "flow:manage"
        assert skipped["message"] == "needs someone with flow:manage in Buchhaltung"


async def test_a_dropped_agent_part_flags_the_flow(app_session: AppSessionFactory) -> None:
    """Review Focus 1: a flow running an agent part the person left out is
    not stored with a placeholder in it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Zwei Agenten",
            "agents": [
                _agent_part(office, "a", str(office.department_id), "Agent A"),
                _agent_part(office, "b", str(office.department_id), "Agent B"),
            ],
            "flow": {
                "spec": _spec(
                    office,
                    _agent_stage("one", "new:a"),
                    _agent_stage("two", "new:b", after="one.completed"),
                )
            },
        }
        proposal = await _propose(db, office, payload)
        outcome = await _apply(db, office, proposal.id, include=["a", "flow"])
        assert set(outcome["created"]["agents"]) == {"a"}
        (skipped,) = outcome["skipped"]
        assert skipped["part"] == "flow" and skipped["blockedBy"] == ["b"]
        assert outcome["flowDraftId"] is None and flow_draft(proposal) is None
        assert _no_placeholder(proposal.result.get("applied"))


async def test_a_refused_part_lands_nothing(app_session: AppSessionFactory) -> None:
    """All or nothing over the included parts: the flow, validated again with
    the real ids, refuses (its approval department was archived meanwhile),
    so the department and the agent created before it are gone too, and the
    proposal names the part."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Neue Abteilung mit Freigabe",
            "departments": [{"key": "sales", "name": "Vertrieb"}],
            "agents": [_agent_part(office, "writer", "newdept:sales", "Angebotsschreiber")],
            "flow": {
                "spec": _spec(
                    office,
                    _agent_stage("draft", "new:writer"),
                    _approval_stage("ok", office.other_department_id, after="draft.completed"),
                )
            },
        }
        proposal = await _propose(db, office, payload)
        other = await db.get(m.Department, office.other_department_id)
        assert other is not None
        other.deleted_at = func.now()
        await db.flush()
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "flow_invalid"
        assert caught.value.issues and caught.value.issues[0].part == "flow"
        assert await _department_named(db, tenant, "Vertrieb") is None
        assert await _agent_named(db, tenant, "Angebotsschreiber") is None
        assert proposal.status == "draft"
        assert proposal.result["refusal"] == "flow_invalid"
        assert proposal.result["failedPart"] == "flow"


async def test_a_name_taken_since_refuses_with_the_part(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Zwei Agenten",
            "departments": [{"key": "sales", "name": "Vertrieb"}],
            "agents": [
                _agent_part(office, "writer", "newdept:sales", "Angebotsschreiber"),
                _agent_part(office, "checker", str(office.department_id), "Prüfer"),
            ],
        }
        proposal = await _propose(db, office, payload)
        await _existing_agent(db, office, "Prüfer")
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "name_taken"
        assert proposal.result["failedPart"] == "checker"
        assert await _department_named(db, tenant, "Vertrieb") is None


def _junk(office: BuilderOffice, case: str) -> object:
    agent = _agent_part(office, "a", str(office.department_id), "Agent A")
    if case == "not_an_object":
        return ["agents"]
    if case == "too_many_agents":
        return {
            "summary": "Viele",
            "agents": [
                _agent_part(office, f"a{i}", str(office.department_id), f"Agent {i}")
                for i in range(MAX_AGENT_PARTS + 1)
            ],
        }
    if case == "too_many_stages":
        stages = [_agent_stage("s0", "new:a")] + [
            _agent_stage(f"s{i}", "new:a", after=f"s{i - 1}.completed")
            for i in range(1, MAX_FLOW_STAGES + 1)
        ]
        return {"summary": "Lang", "agents": [agent], "flow": {"spec": _spec(office, *stages)}}
    if case == "payload_too_large":
        return {"summary": "Groß", "rationale": "x" * 300_000, "agents": [agent]}
    if case == "unknown_operation_type":
        agent["operations"].append({"type": "agent.teleport", "agentRef": "$new"})
        return {"summary": "Teleport", "agents": [agent]}
    if case == "unknown_change_type":
        return {
            "summary": "Capa",
            "agentChanges": [
                {"key": "c", "operation": {"type": "capa.install", "diskPluginId": "x"}}
            ],
        }
    if case == "missing_part_key":
        del agent["key"]
        return {"summary": "Ohne Schlüssel", "agents": [agent]}
    if case == "missing_summary":
        return {"agents": [agent]}
    if case == "unknown_field":
        return {"summary": "Extra", "agents": [agent], "budget": 5}
    if case == "undeclared_new_agent":
        return {
            "summary": "Geist",
            "agents": [agent],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:ghost"))},
        }
    if case == "undeclared_new_department":
        agent["department"] = "newdept:nowhere"
        return {"summary": "Wo", "agents": [agent]}
    if case == "duplicate_key":
        return {"summary": "Doppelt", "agents": [agent, dict(agent)]}
    if case == "empty":
        return {"summary": "Nichts"}
    raise AssertionError(case)


_JUNK_CODES = {
    "not_an_object": "invalid",
    "too_many_agents": "too_many_agents",
    "too_many_stages": "too_many_stages",
    "payload_too_large": "payload_too_large",
    "unknown_operation_type": "type_not_allowed",
    "unknown_change_type": "type_not_allowed",
    "missing_part_key": "missing_key",
    "missing_summary": "missing_key",
    "unknown_field": "unknown_field",
    "undeclared_new_agent": "unknown_new_agent",
    "undeclared_new_department": "unknown_department_ref",
    "duplicate_key": "duplicate_key",
    "empty": "empty",
}


@pytest.mark.parametrize("case", sorted(_JUNK_CODES))
async def test_model_junk_is_refused_readably_and_stores_nothing(
    app_session: AppSessionFactory, case: str
) -> None:
    """Review Focus 5: refused with issues the model can act on, nothing
    crashes and nothing is stored half-way."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        before = await db.scalar(select(func.count()).select_from(CopilotOperation))
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, _junk(office, case))  # type: ignore[arg-type]
        issues = caught.value.issues
        assert issues, case
        assert _JUNK_CODES[case] in {i.code for i in issues}, [i.as_json() for i in issues]
        assert all(isinstance(i.message, str) and len(i.message) > 10 for i in issues)
        assert all(len(json.dumps(i.as_json())) < 2_000 for i in issues)
        stored = await db.scalar(
            select(func.count())
            .select_from(CopilotProposal)
            .where(CopilotProposal.kind == SOLUTION_KIND)
        )
        assert stored == 0
        assert await db.scalar(select(func.count()).select_from(CopilotOperation)) == before


async def test_a_solution_expires_after_seven_days(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Ein Agent",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
        }
        proposal = await _propose(db, office, payload)
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id, now=NOW + dt.timedelta(days=8))
        assert caught.value.code == "expired"
        assert proposal.status == "expired"
        assert await _agent_named(db, tenant, "Agent A") is None


async def test_only_the_owner_applies_and_only_once(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Ein Agent",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
        }
        proposal = await _propose(db, office, payload)
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id, seat=office.lead, role="member")
        assert caught.value.code == "not_found"
        await _apply(db, office, proposal.id)
        with pytest.raises(SolutionInvalid) as again:
            await _apply(db, office, proposal.id)
        assert again.value.code == "already_applied"


async def test_a_new_solution_supersedes_the_chats_open_one(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Ein Agent",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
        }
        first = await _propose(db, office, payload)
        second = await _propose(db, office, payload)
        assert first.status == "superseded" and second.status == "draft"


async def test_a_builder_request_awaiting_approval_is_not_replaced(
    app_session: AppSessionFactory,
) -> None:
    """As the builder refuses: the chat's request waits for its decision, and
    a solution neither supersedes it nor is stored. Once it is due, it
    expires and the solution is stored."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        waiting = await propose_as_admin(db, office, invoice_checker_ops(office), now=NOW)
        waiting.status = "awaiting_approval"
        await db.flush()
        payload = {
            "summary": "Ein Agent",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
        }
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, payload)
        assert caught.value.code == "awaiting_approval"
        assert [i.code for i in caught.value.issues] == ["awaiting_approval"]
        assert "wait for the decision" in caught.value.issues[0].message
        assert waiting.status == "awaiting_approval"
        stored = await db.scalar(
            select(func.count())
            .select_from(CopilotProposal)
            .where(CopilotProposal.kind == SOLUTION_KIND)
        )
        assert stored == 0
        later = await _propose(db, office, payload, now=NOW + dt.timedelta(days=8))
        assert later.status == "draft"
        assert waiting.status == "expired"


async def test_parts_the_member_cannot_see_are_refused(app_session: AppSessionFactory) -> None:
    """A department outside the member's reach reads as unknown, never as a
    permission verdict that would confirm it exists."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Fremd",
            "agents": [_agent_part(office, "b", str(office.other_department_id), "Agent B")],
        }
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, payload, seat=office.lead, role="member")
        assert [(i.code, i.part) for i in caught.value.issues] == [("department_unknown", "b")]


async def test_a_flow_with_an_agent_awaiting_hire_is_still_drafted(
    app_session: AppSessionFactory,
) -> None:
    """The hire gate holds the new agent (Ruling A11), so the flow cannot be
    published yet -- but it is a draft, so it is stored, with a notice,
    instead of refusing the whole solution."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:6]}",
                name="T",
                tier="standard",
                region="eu",
                settings={"require_hire_approval": True},
            )
        )
        await db.flush()
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Ein Agent mit Flow",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:a"))},
        }
        proposal = await _propose(db, office, payload)
        outcome = await _apply(db, office, proposal.id)
        agent = await _agent_named(db, tenant, "Agent A")
        assert agent is not None and agent.status == "pending_approval"
        hire = (
            await db.execute(
                select(m.ApprovalRequest).where(m.ApprovalRequest.action_type == "hire_agent")
            )
        ).scalar_one()
        assert hire.agent_id == agent.id
        assert outcome["flowDraftId"] == str(proposal.id)
        draft = flow_draft(proposal)
        assert draft is not None and draft["spec"]["stages"][0]["agent"]["agent_id"] == str(
            agent.id
        )
        assert proposal.result["notices"]["flow"] == ["flow_agent_awaiting_hire"]


async def test_a_changed_agent_archived_since_refuses_the_solution(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        payload = {
            "summary": "Neuer Agent und eine Änderung",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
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
        }
        proposal = await _propose(db, office, payload)
        rater.deleted_at = func.now()
        await db.flush()
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "agent_unknown"
        assert proposal.result["failedPart"] == "mission"
        assert await _agent_named(db, tenant, "Agent A") is None


async def test_a_new_agent_the_member_may_not_start_refuses_the_flow(
    app_session: AppSessionFactory,
) -> None:
    """A placeholder counts as reachable only if the member may create the
    agent AND start it there (`run:start`), so propose agrees with apply and
    publish. The lead may create agents in Buchhaltung but holds no run:start.
    (flow:manage is not delegatable to a composed role, so the flow itself is
    then skipped for the lead -- its spec is still checked when proposed.)"""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        payload = {
            "summary": "Ein Agent mit Flow",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:a"))},
        }
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, payload, seat=office.lead, role="member")
        assert [(i.code, i.part, i.stage_id) for i in caught.value.issues] == [
            ("agent_not_startable", "flow", "one")
        ]
        assert "may not start" in caught.value.issues[0].message
        await _grant(db, office, office.lead, RUN_START)
        proposal = await _propose(db, office, payload, seat=office.lead, role="member")
        outcome = await _apply(db, office, proposal.id, seat=office.lead, role="member")
        assert set(outcome["created"]["agents"]) == {"a"}
        assert [(s["part"], s["needs"]) for s in outcome["skipped"]] == [("flow", "flow:manage")]


async def test_change_parts_need_the_rights_their_routes_ask(
    app_session: AppSessionFactory,
) -> None:
    """The lead may edit agents in Buchhaltung (agent:manage) but holds neither
    trigger:manage nor agent_version:publish: the trigger is skipped with the
    right it needs, the mission lands in the working copy, unpublished, and
    the skill is assigned -- `POST /agents/{id}/skills` asks the agent-write
    rule alone, not skill:manage."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        published = rater.current_version_id
        payload = {
            "summary": "Bewerter anpassen",
            "agentChanges": [
                {
                    "key": "mission",
                    "operation": {
                        "type": "agent.mission.set",
                        "agentId": str(rater.id),
                        "mission": "Bewertet jede Anfrage.",
                    },
                },
                {
                    "key": "skill",
                    "operation": {
                        "type": "agent.skill.assign",
                        "agentId": str(rater.id),
                        "skillVersionId": str(office.skill_version_id),
                    },
                },
                {
                    "key": "daily",
                    "operation": {
                        "type": "trigger.create",
                        "agentId": str(rater.id),
                        "kind": "cron",
                        "taskText": "Bewerte die Anfragen.",
                        "cronExpression": "0 7 * * 1-5",
                    },
                },
            ],
        }
        proposal = await _propose(db, office, payload, seat=office.lead, role="member")
        verdicts = {v["key"]: v for v in proposal.result["verdicts"]}
        assert verdicts["daily"]["allowed"] is False
        assert verdicts["daily"]["needs"] == perm(TRIGGER, MANAGE)
        assert verdicts["mission"]["allowed"] is True
        assert verdicts["mission"]["unpublished"] is True
        assert verdicts["mission"]["message"] == "saved as draft, needs someone who may publish"
        assert verdicts["skill"]["allowed"] is True and verdicts["skill"]["unpublished"] is False

        outcome = await _apply(db, office, proposal.id, seat=office.lead, role="member")
        assert outcome["created"]["changes"] == ["mission", "skill"]
        (skipped,) = outcome["skipped"]
        assert skipped["part"] == "daily" and skipped["needs"] == perm(TRIGGER, MANAGE)
        assert skipped["message"] == "needs someone with trigger:manage in Buchhaltung"
        assert outcome["unpublished"] == [
            {
                "part": "mission",
                "needs": AGENT_VERSION_PUBLISH,
                "message": "saved as draft, needs someone who may publish",
            }
        ]
        await db.refresh(rater)
        assert rater.mission == "Bewertet jede Anfrage."
        assert rater.current_version_id == published, "never published by the lead"
        triggers = await db.scalar(
            select(func.count()).select_from(m.Trigger).where(m.Trigger.agent_id == rater.id)
        )
        assert triggers == 0
        assigned = await db.scalar(
            select(func.count())
            .select_from(m.SkillAssignment)
            .where(
                m.SkillAssignment.agent_id == rater.id,
                m.SkillAssignment.skill_version_id == office.skill_version_id,
            )
        )
        assert assigned == 1


async def test_a_change_whose_model_was_disabled_since_refuses(
    app_session: AppSessionFactory,
) -> None:
    """Apply runs a change's checks again: a model switched off since refuses."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        payload = {
            "summary": "Modell wechseln",
            "agentChanges": [
                {
                    "key": "model",
                    "operation": {
                        "type": "agent.model.switch",
                        "agentId": str(rater.id),
                        "modelConfigId": str(office.model_id),
                    },
                }
            ],
        }
        proposal = await _propose(db, office, payload)
        model = await db.get(m.ModelConfig, office.model_id)
        assert model is not None
        model.chat_enabled = False
        await db.flush()
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "model_not_allowed"
        assert proposal.result["failedPart"] == "model"


async def test_only_who_may_see_flows_may_edit_one(app_session: AppSessionFactory) -> None:
    """The card shows an edited flow's stages: proposing an edit of a flow
    needs sight of it, as `GET /flows` lists it -- a flow with no owner only
    for tenant-wide `flow:view`, and a missing one answers the same."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _grant(db, office, office.lead, perm(FLOW, MANAGE), RUN_START)
        flow = m.Flow(tenant_id=tenant, name="angebote")
        db.add(flow)
        await db.flush()
        for flow_id in (flow.id, uuid.uuid4()):
            payload = {
                "summary": "Freigabe ergänzen",
                "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
                "flow": {
                    "spec": _spec(office, _agent_stage("one", "new:a")),
                    "flowId": str(flow_id),
                },
            }
            with pytest.raises(SolutionInvalid) as caught:
                await _propose(db, office, payload, seat=office.lead, role="member")
            assert [issue.code for issue in caught.value.issues] == ["flow_not_visible"]
            assert "may not see this flow" in caught.value.issues[0].message
        assert (
            await db.execute(select(func.count()).select_from(CopilotProposal))
        ).scalar_one() == 0


async def test_a_handoff_to_an_unusable_department_is_refused(
    app_session: AppSessionFactory,
) -> None:
    """Like an approval's department: a handoff to an archived, unknown or
    personal department is a readable issue, and nothing is stored."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        type_name = f"deal.{uuid.uuid4().hex[:6]}"
        db.add(m.HandoffType(tenant_id=tenant, name=type_name, payload_schema={}))
        other = await db.get(m.Department, office.other_department_id)
        assert other is not None
        other.deleted_at = NOW
        await db.flush()
        for target in (office.other_department_id, uuid.uuid4()):
            stage = {
                "id": "send",
                "kind": "handoff",
                "handoff": {"type": type_name, "to_department_id": str(target)},
            }
            payload = {"summary": "Übergabe", "flow": {"spec": _spec(office, stage)}}
            with pytest.raises(SolutionInvalid) as caught:
                await _propose(db, office, payload)
            issues = caught.value.issues
            assert [(i.code, i.stage_id) for i in issues] == [
                ("handoff_department_unusable", "send")
            ]
            assert "missing, archived or personal" in issues[0].message
        assert (
            await db.execute(select(func.count()).select_from(CopilotProposal))
        ).scalar_one() == 0


async def test_a_refusal_names_no_department_the_proposer_may_not_see(
    app_session: AppSessionFactory,
) -> None:
    """A personal department's name is usually a person's: a lead seated in
    Buchhaltung alone, handing off to somebody else's personal department, is
    refused by the department's id, never its name."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        personal = m.Department(
            tenant_id=tenant,
            name="Erika Mustermann",
            kind="personal",
            owner_member_id=office.employee.member_id,
            frame={"closed": True},
        )
        db.add(personal)
        type_name = f"deal.{uuid.uuid4().hex[:6]}"
        db.add(m.HandoffType(tenant_id=tenant, name=type_name, payload_schema={}))
        await db.flush()
        stage = {
            "id": "send",
            "kind": "handoff",
            "handoff": {"type": type_name, "to_department_id": str(personal.id)},
        }
        payload = {"summary": "Übergabe", "flow": {"spec": _spec(office, stage)}}
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, payload, seat=office.lead, role="member")
        messages = " ".join(issue.message for issue in caught.value.issues)
        assert "handoff_department_unusable" in messages
        assert "Erika Mustermann" not in messages
        assert f"The department {personal.id} is a personal department" in messages
        # Who may manage departments tenant-wide reads the name, as on publish.
        with pytest.raises(SolutionInvalid) as named:
            await _propose(db, office, payload)
        assert "'Erika Mustermann' is a personal department" in " ".join(
            issue.message for issue in named.value.issues
        )


async def test_a_handoff_department_archived_since_refuses_the_flow(
    app_session: AppSessionFactory,
) -> None:
    """Apply checks again where the flow hands off: a department archived
    since the proposal refuses the solution, naming the flow, and nothing
    lands."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        type_name = f"deal.{uuid.uuid4().hex[:6]}"
        db.add(m.HandoffType(tenant_id=tenant, name=type_name, payload_schema={}))
        await db.flush()
        stage = {
            "id": "send",
            "kind": "handoff",
            "handoff": {"type": type_name, "to_department_id": str(office.other_department_id)},
        }
        payload = {
            "summary": "Übergabe",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:a"), stage)},
        }
        proposal = await _propose(db, office, payload)
        other = await db.get(m.Department, office.other_department_id)
        assert other is not None
        other.deleted_at = NOW
        await db.flush()
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "flow_invalid"
        issues = caught.value.issues
        assert [(i.code, i.part, i.stage_id) for i in issues] == [
            ("handoff_department_unusable", "flow", "send")
        ]
        assert "part 'flow', stage 'send'" in issues[0].message
        assert "was archived" in issues[0].message
        assert proposal.status == "draft"
        assert proposal.result["failedPart"] == "flow"
        assert await _agent_named(db, tenant, "Agent A") is None


async def test_an_edited_flow_archived_since_refuses_the_flow(
    app_session: AppSessionFactory,
) -> None:
    """An edit of a flow archived (or gone) since the proposal is refused on
    apply with a readable issue on the flow part; nothing lands."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        flow = m.Flow(tenant_id=tenant, name="angebote")
        db.add(flow)
        await db.flush()
        payload = {
            "summary": "Freigabe ergänzen",
            "agents": [_agent_part(office, "a", str(office.department_id), "Agent A")],
            "flow": {"spec": _spec(office, _agent_stage("one", "new:a")), "flowId": str(flow.id)},
        }
        proposal = await _propose(db, office, payload)
        flow.archived_at = NOW
        await db.flush()
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "flow_unknown"
        assert [(i.code, i.part) for i in caught.value.issues] == [("flow_unknown", "flow")]
        assert "archived or removed since" in caught.value.issues[0].message
        assert proposal.status == "draft"
        assert proposal.result["failedPart"] == "flow"
        assert await _agent_named(db, tenant, "Agent A") is None


async def test_a_refusal_names_no_agent_the_proposer_may_not_see(
    app_session: AppSessionFactory,
) -> None:
    """The lead sees only Buchhaltung's agents: a flow running an agent of
    Entwicklung is refused by the agent's id, never its name. The admin, who
    sees it, is not refused at all."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _grant(db, office, office.lead, RUN_START)
        hidden = m.Agent(
            tenant_id=tenant,
            department_id=office.other_department_id,
            name="Geheimprojekt",
            status="idle",
        )
        db.add(hidden)
        await db.flush()
        await publish_version(db, hidden, origin="system")
        payload = {
            "summary": "Fremder Agent",
            "flow": {"spec": _spec(office, _agent_stage("one", str(hidden.id)))},
        }
        with pytest.raises(SolutionInvalid) as caught:
            await _propose(db, office, payload, seat=office.lead, role="member")
        assert [(i.code, i.stage_id) for i in caught.value.issues] == [
            ("agent_not_startable", "one")
        ]
        message = caught.value.issues[0].message
        assert "Geheimprojekt" not in message
        assert f"may not start the agent {hidden.id}" in message
        assert (await _propose(db, office, payload)).status == "draft"


async def test_apply_names_no_agent_the_applier_may_not_see(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The apply's flow issues are stored on the proposal (the card reads
    them) and returned: an agent the applier may not see is worded by its
    id. Every role holding flow:manage sees every standard department's
    agents today, so the reader's view is narrowed here directly."""
    from oc8.copilot import solutions

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        agent = await _existing_agent(db, office, "Geheimprojekt")
        payload = {
            "summary": "Bestehender Agent",
            "flow": {"spec": _spec(office, _agent_stage("one", str(agent.id)))},
        }
        proposal = await _propose(db, office, payload)
        agent.pause_reason = "person"
        await db.flush()

        def hidden(*_args: Any) -> Any:
            async def sees(_agent: m.Agent) -> bool:
                return False

            return sees

        monkeypatch.setattr(solutions, "agent_namer", hidden)
        with pytest.raises(SolutionInvalid) as caught:
            await _apply(db, office, proposal.id)
        assert caught.value.code == "flow_invalid"
        messages = " ".join(issue.message for issue in caught.value.issues)
        assert f"The agent {agent.id} is paused" in messages
        assert "Geheimprojekt" not in messages
        assert "Geheimprojekt" not in json.dumps(proposal.result["issues"])
        assert proposal.result["failedPart"] == "flow"


_ON = {"enabled": True, "read": True, "modify": True}


def _systems(agent: m.Agent, narrowing: dict[str, Any]) -> dict[str, Any]:
    change = {"type": "agent.narrowing.set", "agentId": str(agent.id), "narrowing": narrowing}
    return {
        "summary": "Bewerter bekommt ein System",
        "agentChanges": [{"key": "systems", "operation": change}],
    }


@pytest.mark.parametrize(
    "narrowing",
    [
        {"tools": {"odoo": {**_ON, "connection_id": str(uuid.uuid4())}}},
        {"tools": {"odoo": {**_ON, "default_connection_id": "Meier hat gekuendigt"}}},
        {"tools": {"odoo": {**_ON, "note": "x"}}},
        {"tools": {"odoo": {**_ON, "read": "x"}}},
        {"tools": {"odoo": {**_ON, "modify": False}}},
        {"tools": {"odoo": {"read": True}}},
        {"tools": {"odoo": "x"}},
        {"tools": {"odoo": _ON}, "memory": {"company": ["x"]}},
    ],
)
async def test_a_change_of_systems_says_nothing_but_on_off_read_and_modify(
    app_session: AppSessionFactory, narrowing: dict[str, Any]
) -> None:
    """Refused when it is proposed, and when an older one is applied."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        with pytest.raises(SolutionInvalid) as proposed:
            await _propose(db, office, _systems(rater, narrowing))
        (issue,) = proposed.value.issues
        assert issue.code == "system_not_shown"
        for word in ("enabled", "read", "modify", "login", "agent's settings"):
            assert word in issue.message

        proposal = await _propose(db, office, _systems(rater, {"tools": {"odoo": _ON}}))
        row = await db.scalar(
            select(CopilotOperation).where(CopilotOperation.proposal_id == proposal.id)
        )
        assert row is not None
        stored = json.loads(json.dumps(row.configuration))
        (stored.get("operation") or stored)["narrowing"] = narrowing
        row.configuration = stored
        await db.flush()
        with pytest.raises(SolutionInvalid) as applied:
            await _apply(db, office, proposal.id)
        assert applied.value.code == "system_not_shown"
        assert proposal.result["failedPart"] == "systems"
        assert not rater.narrowing


@pytest.mark.parametrize("pin", ["connection_id", "default_connection_id"])
async def test_a_change_of_systems_keeps_what_it_does_not_name(
    app_session: AppSessionFactory, pin: str
) -> None:
    """What was off stays off, a chosen login stays, and so does what the agent may remember:
    also what a person set only after it was proposed."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        proposal = await _propose(db, office, _systems(rater, {"tools": {"odoo": _ON}}))
        chosen = {**_ON, pin: str(uuid.uuid4())}
        rater.narrowing = {
            "tools": {"zz_off": {"enabled": False}, "zz_login": chosen},
            "memory": {"company": []},
            "kbs": [],
        }
        await db.flush()
        await _apply(db, office, proposal.id)
        assert rater.narrowing == {
            "tools": {"zz_off": {**_ON, "enabled": False}, "zz_login": chosen, "odoo": _ON},
            "memory": {"company": []},
            "kbs": [],
        }


async def test_two_changes_of_one_agents_systems_both_hold(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        rater.narrowing = {"tools": {"odoo": _ON}}
        await db.flush()
        payload = _systems(rater, {"tools": {"odoo": {"enabled": False}}})
        second = _systems(rater, {"tools": {}})["agentChanges"][0]
        payload["agentChanges"].append({**second, "key": "again"})
        proposal = await _propose(db, office, payload)
        await _apply(db, office, proposal.id)
        assert rater.narrowing["tools"]["odoo"]["enabled"] is False


@pytest.mark.parametrize(
    ("held", "code"),
    [
        ({"zz_other": {**_ON, "limits": [{"tools": ["a"], "max": 1, "per": "day"}]}}, "limits"),
        ({"zz_other": {**_ON, "only": ["read_one"]}}, "limits"),
        ({"zz_other": {**_ON, "modify": False}}, "limits"),
        ({"zz_other": {"enabled": False, "approval_eur": 5}}, "limits"),
        ({"odoo": {"enabled": False, "read": True, "modify": False}}, "limits"),
        ({"odoo": {**_ON, "limits": [{"tools": ["a"], "max": 1, "per": "day"}]}}, "limits"),
        ({"odoo": {"enabled": False, "connection_id": "x"}}, "login"),
    ],
)
async def test_a_change_of_systems_that_cannot_keep_a_limit_is_refused(
    app_session: AppSessionFactory, held: dict[str, Any], code: str
) -> None:
    """A limit from before rules cannot be written again, and a login that was off would be
    used without anybody having read of it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        change = _systems(rater, {"tools": {"odoo": _ON}})
        proposal = await _propose(db, office, change)
        rater.narrowing = {"tools": held}
        await db.flush()
        with pytest.raises(SolutionInvalid) as applied:
            await _apply(db, office, proposal.id)
        assert applied.value.code == f"system_{code}_held"
        with pytest.raises(SolutionInvalid) as proposed:
            await _propose(db, office, change)
        (issue,) = proposed.value.issues
        assert issue.code == f"system_{code}_held" and "agent's settings" in issue.message
        assert rater.narrowing == {"tools": held}


async def test_after_a_change_of_systems_an_agent_may_do_no_more_than_it_names() -> None:
    """Whatever the agent held."""
    from oc8.api.v1.agents_write import assignment_narrowing
    from oc8.copilot.solutions import merged_systems
    from oc8.guardrails.runtime import assigned_policies
    from oc8.memory.policy import authorize_memory_read

    rng = random.Random(87)
    names = ["odoo", "mail", "files", "crm"]
    extras: list[dict[str, Any]] = [
        *({}, {}, {}, {"connection_id": "c1"}, {"default_connection_id": "c2"}),
        *({"limits": [{"tools": ["a"], "max": 1, "per": "day"}]}, {"only": ["a"]}),
        *({"approval_eur": 5}, {"read": False}, {"modify": False}),
    ]
    frame = {
        "tools": {"odoo": {"enabled": True}, "mail": {"enabled": False}, "crm": {"enabled": True}},
        "memory": {"company": ["read"]},
    }
    merged_ones = 0
    for _ in range(3000):
        held: dict[str, Any] = {
            "tools": {
                name: {**_ON, "enabled": rng.random() < 0.5, **rng.choice(extras)}
                for name in names
                if rng.random() < 0.5
            }
        }
        if rng.random() < 0.5:
            held["memory"] = {"company": rng.choice([[], ["read"]])}
        named = {name: {"enabled": rng.random() < 0.5} for name in names if rng.random() < 0.4}
        merged = merged_systems(held, {"tools": named})
        if isinstance(merged, str):
            continue
        merged_ones += 1
        after = assignment_narrowing(merged, frame)
        was, now = assigned_policies(frame, held), assigned_policies(frame, after)
        for name in names:
            may = name in now and now[name].enabled
            if name in named:
                assert not may or named[name]["enabled"]
            else:
                assert was.get(name) == now.get(name), (held, named, name)
        assert authorize_memory_read(frame, after, "company") is authorize_memory_read(
            frame, held, "company"
        )
    assert merged_ones > 500


@pytest.mark.parametrize("entry", [{"enabled": True}, {"enabled": False}])
async def test_a_kept_system_the_department_switched_off_is_no_reason_to_refuse(
    app_session: AppSessionFactory, entry: dict[str, bool]
) -> None:
    """Only what the change names is checked against the department."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        rater.narrowing = {"tools": {"crm": _ON}}
        department = await db.get_one(m.Department, rater.department_id)
        frame = dict(department.frame)
        department.frame = {**frame, "tools": {**frame["tools"], "crm": {"enabled": False}}}
        await db.flush()
        proposal = await _propose(db, office, _systems(rater, {"tools": {"odoo": entry}}))
        await _apply(db, office, proposal.id)
        assert rater.narrowing["tools"]["odoo"]["enabled"] is entry["enabled"]
        assert rater.narrowing["tools"]["crm"]["enabled"] is True
        assert "crm" not in (rater.narrowing_overridden_keys or [])
        with pytest.raises(SolutionInvalid):
            await _propose(db, office, _systems(rater, {"tools": {"crm": _ON}}))


def test_a_system_that_was_only_off_can_be_switched_on() -> None:
    from oc8.copilot.solutions import merged_systems

    held = {"tools": {"odoo": {"enabled": False, "read": False, "modify": False}}}
    assert merged_systems(held, {"tools": {"odoo": _ON}}) == {"tools": {"odoo": _ON}}


@pytest.mark.parametrize("entry", [_ON, {"enabled": False}])
async def test_a_plain_change_of_systems_goes_on(
    app_session: AppSessionFactory, entry: dict[str, bool]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        rater = await _existing_agent(db, office, "Bewerter")
        proposal = await _propose(db, office, _systems(rater, {"tools": {"odoo": entry}}))
        await _apply(db, office, proposal.id)
        assert rater.narrowing["tools"]["odoo"]["enabled"] is entry["enabled"]
