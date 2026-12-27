"""The solution card's routes: read and apply (owner only), and the flow draft
the editor opens (owner only, `flow:manage`). The card expires with the
proposal; the flow draft a week after its apply."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import Principal, get_identity_provider
from oc8.copilot.models import CopilotProposal
from oc8.copilot.solutions import create_solution_proposal
from oc8.events.sources import PollResult
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office
from tests.events.polled import EVENT_TYPE, FakePoller, Polled, install_capa, register, use_kek

pytestmark = pytest.mark.asyncio


def _headers(tenant: uuid.UUID, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _payload(office: BuilderOffice) -> dict[str, Any]:
    return {
        "summary": "Angebote aus Anfragen",
        "rationale": "Zwei Schritte mit Freigabe.",
        "departments": [{"key": "sales", "name": "Vertrieb"}],
        "agents": [
            {
                "key": "writer",
                "department": "newdept:sales",
                "operations": [
                    {
                        "type": "agent.create",
                        "ref": "$new",
                        "name": "Angebotsschreiber",
                        "roleTitle": "Angebote",
                        "mission": "Schreibt Angebote.",
                    }
                ],
            }
        ],
        "flow": {
            "spec": {
                "id": f"angebote-{uuid.uuid4().hex[:8]}",
                "version": "1.0.0",
                "trigger": {
                    "event": "deal.opened",
                    "from_department_id": str(office.department_id),
                },
                "stages": [
                    {
                        "id": "draft",
                        "kind": "agent",
                        "agent": {
                            "agent_id": "new:writer",
                            "instruction": "Schreibe ein Angebot für {{customer}}",
                            "result_fields": [{"name": "amount", "type": "number"}],
                        },
                    }
                ],
            },
            "layout": {"draft": {"x": 0, "y": 0}},
        },
    }


async def _seed(
    app_session: AppSessionFactory, *, now: dt.datetime | None = None
) -> tuple[BuilderOffice, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=_payload(office),
            now=now or dt.datetime.now(tz=dt.UTC),
        )
        return office, proposal.id


async def test_the_owner_reads_applies_and_opens_the_flow_draft(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    lead = _headers(office.tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        body = card.json()
        assert body["status"] == "draft" and body["mayApply"] is True
        assert body["summary"] == "Angebote aus Anfragen"
        parts = {p["key"]: p for p in body["parts"]}
        assert set(parts) == {"sales", "writer", "flow"}
        assert parts["writer"]["title"] == "Angebotsschreiber"
        assert parts["writer"]["newDepartment"] == "sales"
        assert parts["flow"]["dependsOn"] == ["writer"]
        assert body["flowDraftId"] is None

        # Anybody else: the solution does not exist.
        assert (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=lead)).status_code == 404
        assert (
            await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=lead, json={})
        ).status_code == 404
        # No draft before apply.
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)).status_code == 404

        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
        body = applied.json()
        assert body["status"] == "applied"
        assert set(body["created"]["agents"]) == {"writer"}
        assert body["skipped"] == []
        assert body["flowDraftId"] == str(pid)
        agent_id = body["created"]["agents"]["writer"]

        draft = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert draft.status_code == 200, draft.text
        got = draft.json()
        assert got["spec"]["stages"][0]["agent"]["agent_id"] == agent_id
        assert got["layout"] == {"draft": {"x": 0, "y": 0}}
        assert "new:" not in json.dumps(got)
        # The editor's draft needs flow:manage, and is the owner's alone.
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=lead)).status_code == 403
        other = _headers(office.tenant, "other-admin", "org_admin")
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=other)).status_code == 404
        assert (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=other)).status_code == 404

        again = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert again.status_code == 409
        assert again.json()["detail"]["error"] == "solution:already_applied"


async def test_an_unknown_part_is_refused_with_issues(app_session: AppSessionFactory) -> None:
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        refused = await c.post(
            f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={"include": ["nope"]}
        )
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["error"] == "solution:unknown_part"
        assert detail["issues"][0]["part"] == "nope"


async def test_an_expired_solution_reads_as_expired_and_does_not_apply(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, now=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=8))
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200
        assert card.json()["status"] == "expired" and card.json()["mayApply"] is False
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 409
        assert applied.json()["detail"]["error"] == "solution:expired"


async def test_the_audit_names_the_chat_a_solution_was_applied_from(
    app_session: AppSessionFactory,
) -> None:
    """By it `audit._of_others_chats` finds whose the parts' keys are."""
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
    async with app_session(office.tenant) as db:
        session = await db.scalar(
            select(CopilotProposal.session_id).where(CopilotProposal.id == pid)
        )
        [said] = await db.scalars(
            select(m.AuditEvent.resource).where(m.AuditEvent.action == "solution.applied")
        )
    assert session is not None and said["chat_session_id"] == str(session)


async def test_the_flow_draft_lives_seven_days_from_apply(app_session: AppSessionFactory) -> None:
    """A solution applied late in its week still leaves the editor a week:
    the draft's expiry counts from the apply, not from the proposal."""
    office, pid = await _seed(app_session, now=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=6))
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None and proposal.result is not None
        stored = dt.datetime.fromisoformat(proposal.result["flowDraftExpiresAt"])
        assert stored - dt.datetime.now(tz=dt.UTC) > dt.timedelta(days=6, hours=23)
        # The proposal's own week runs out ...
        proposal.expires_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=1)
    async with LifespanManager(app), _client(app) as c:
        draft = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert draft.status_code == 200, draft.text
        assert dt.datetime.fromisoformat(draft.json()["expiresAt"]) == stored
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None and proposal.result is not None
        # ... and only the draft's own expiry ends it.
        past = (dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=1)).isoformat()
        proposal.result = {**proposal.result, "flowDraftExpiresAt": past}
    async with LifespanManager(app), _client(app) as c:
        gone = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert gone.status_code == 410, gone.text


async def _published_flow(db: Any, office: BuilderOffice, semver: str) -> m.Flow:
    flow = m.Flow(tenant_id=office.tenant, name=f"angebote-{uuid.uuid4().hex[:6]}")
    db.add(flow)
    await db.flush()
    await _publish_flow_version(db, office, flow, semver)
    return flow


async def _publish_flow_version(db: Any, office: BuilderOffice, flow: m.Flow, semver: str) -> None:
    version = m.FlowVersion(
        tenant_id=office.tenant,
        flow_id=flow.id,
        semver=semver,
        spec={"id": flow.name, "version": semver, "stages": []},
        artifact_hash=uuid.uuid4().bytes,
    )
    db.add(version)
    await db.flush()
    flow.current_version_id = version.id
    await db.flush()


async def test_the_draft_keeps_the_base_the_server_read(app_session: AppSessionFactory) -> None:
    """`baseSemver` is the server's: the changed flow's current version when
    the edit was proposed -- never the model's claim. Somebody publishing a
    newer version in between leaves the draft's base behind, so the editor
    can tell it is stale."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        flow = await _published_flow(db, office, "1.0.0")
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        payload = _payload(office)
        payload["flow"]["flowId"] = str(flow.id)
        payload["flow"]["baseSemver"] = "9.9.9"  # the model's guess: ignored
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        assert proposal.result["flow"]["baseSemver"] == "1.0.0"
        pid, flow_id = proposal.id, flow.id
    admin = _headers(tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
    async with app_session(tenant) as db:
        current = await db.get(m.Flow, flow_id)
        assert current is not None
        await _publish_flow_version(db, office, current, "1.1.0")
    async with LifespanManager(app), _client(app) as c:
        draft = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert draft.status_code == 200, draft.text
        assert draft.json()["flowId"] == str(flow_id)
        assert draft.json()["baseSemver"] == "1.0.0"
        assert draft.json()["baseSemver"] != "1.1.0"


async def test_a_new_flow_has_no_base_whatever_the_model_says(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        payload = _payload(office)
        payload["flow"]["baseSemver"] = "bogus"
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        assert "baseSemver" not in proposal.result["flow"]


def _described_payload(office: BuilderOffice) -> dict[str, Any]:
    """`_payload` with an agent that brings a model, a skill and a schedule,
    and a flow that also asks Buchhaltung to approve."""
    payload = _payload(office)
    payload["agents"][0]["operations"] += [
        {"type": "agent.model.switch", "agentRef": "$new", "modelConfigId": str(office.model_id)},
        {
            "type": "agent.skill.assign",
            "agentRef": "$new",
            "skillVersionId": str(office.skill_version_id),
        },
        {
            "type": "trigger.create",
            "agentRef": "$new",
            "kind": "cron",
            "taskText": "Schreib die Angebote.",
            "cronExpression": "0 7 * * 1-5",
        },
    ]
    stages = payload["flow"]["spec"]["stages"]
    stages[0]["title"] = "Angebot schreiben"
    stages.append(
        {
            "id": "ok",
            "kind": "approval",
            "after": "draft.completed",
            "approval": {"department_id": str(office.department_id), "title": "Freigabe"},
        }
    )
    return payload


async def _propose(db: Any, office: BuilderOffice, payload: dict[str, Any]) -> CopilotProposal:
    member = await db.get(m.OrgMember, office.admin.member_id)
    assert member is not None
    return await create_solution_proposal(
        db,
        principal=Principal(subject="admin", tenant_id=office.tenant, role="org_admin"),
        member=member,
        session_id=office.admin.session_id,
        payload=payload,
        now=dt.datetime.now(tz=dt.UTC),
    )


async def test_the_card_describes_each_part(app_session: AppSessionFactory) -> None:
    """The card shows a new agent's model, skills and schedule, and the
    flow's stages with whom each one asks -- names, never placeholders."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        pid = (await _propose(db, office, _described_payload(office))).id
    admin = _headers(tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        body = card.json()
    parts = {p["key"]: p for p in body["parts"]}
    writer = parts["writer"]
    assert writer["model"] == "stub"
    assert writer["skills"] == ["Rechnungen prüfen"]
    assert [(t["kind"], t["cronExpression"]) for t in writer["triggers"]] == [
        ("cron", "0 7 * * 1-5")
    ]
    flow = parts["flow"]
    assert flow["flowId"] is None and flow["diff"] is None and flow["stale"] is False
    assert flow["editsFlow"] is False
    assert flow["stages"] == [
        {
            "id": "draft",
            "kind": "agent",
            "title": "Angebot schreiben",
            "target": "Angebotsschreiber",
            "handoffType": None,
        },
        {
            "id": "ok",
            "kind": "approval",
            "title": None,
            "target": "Buchhaltung",
            "handoffType": None,
        },
    ]
    assert "new:" not in json.dumps(flow["stages"])
    assert body["notices"] == {}


async def test_an_edit_shows_what_it_changes_and_when_it_went_stale(
    app_session: AppSessionFactory,
) -> None:
    """An edit names the stages it adds, changes and removes against the
    version it was planned on; a newer version since makes it stale."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        flow = await _published_flow(db, office, "1.0.0")
        payload = _described_payload(office)
        version = await db.get(m.FlowVersion, flow.current_version_id)
        assert version is not None
        draft_stage = dict(payload["flow"]["spec"]["stages"][0])
        version.spec = {
            "id": flow.name,
            "version": "1.0.0",
            "stages": [
                {**draft_stage, "title": "Alter Titel"},
                {"id": "gone", "kind": "agent", "agent": {"agent_id": str(uuid.uuid4())}},
            ],
        }
        await db.flush()
        payload["flow"]["flowId"] = str(flow.id)
        pid, flow_id = (await _propose(db, office, payload)).id, flow.id
    admin = _headers(tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
        flow_part = next(p for p in body["parts"] if p["key"] == "flow")
        assert flow_part["flowId"] == str(flow_id)
        assert flow_part["diff"] == {"added": ["ok"], "changed": ["draft"], "removed": ["gone"]}
        assert flow_part["stale"] is False
    async with app_session(tenant) as db:
        current = await db.get(m.Flow, flow_id)
        assert current is not None
        await _publish_flow_version(db, office, current, "1.1.0")
    async with LifespanManager(app), _client(app) as c:
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
        flow_part = next(p for p in body["parts"] if p["key"] == "flow")
        assert flow_part["stale"] is True


async def test_the_card_carries_the_notices_of_its_apply(app_session: AppSessionFactory) -> None:
    office, pid = await _seed(app_session)
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None
        proposal.result = {
            **proposal.result,
            "notices": {"flow": ["flow_agent_awaiting_hire"], "writer": ["trigger_needs_login"]},
        }
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
    assert body["notices"] == {
        "flow": ["flow_agent_awaiting_hire"],
        "writer": ["trigger_needs_login"],
    }


def _renamed(office: BuilderOffice, suffix: str) -> dict[str, Any]:
    """`_payload` under names of its own: the first one's are taken once applied."""
    payload = _payload(office)
    payload["departments"][0]["name"] = f"Vertrieb {suffix}"
    payload["agents"][0]["operations"][0]["name"] = f"Angebotsschreiber {suffix}"
    return payload


class _Recorder:
    def __init__(self) -> None:
        self.member_events: list[tuple[list[uuid.UUID], str, dict[str, Any]]] = []

    async def publish_member_event(  # type: ignore[no-untyped-def]
        self, tenant_id, member_ids, type_, data, *, source
    ):
        self.member_events.append((list(member_ids), type_, data))

    async def publish_event(  # type: ignore[no-untyped-def]
        self, tenant_id, type_, data, *, source
    ):
        return None


async def test_the_owners_other_tabs_hear_of_an_apply_and_a_replacement(
    app_session: AppSessionFactory,
) -> None:
    """Like the builder card: ids only, to the owner, after the commit -- on
    apply, and when a newer proposal replaces the card."""
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    rec = _Recorder()
    with patch("oc8.realtime.emit.get_event_bus", return_value=rec):
        app = create_app()
        async with LifespanManager(app), _client(app) as c:
            applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
            assert applied.status_code == 200, applied.text
        async with app_session(office.tenant) as db:
            replaced = (await _propose(db, office, _renamed(office, "Zwei"))).id
            newer = (await _propose(db, office, _renamed(office, "Drei"))).id
            assert newer != replaced
        await asyncio.sleep(0.05)
    told = [e for e in rec.member_events if e[1] == "copilot.solution"]
    assert all(e[0] == [office.admin.member_id] for e in told)
    ids = {e[2]["proposal_id"] for e in told}
    assert {str(pid), str(replaced)} <= ids
    assert {"proposal_id": str(pid), "session_id": str(office.admin.session_id)} in [
        e[2] for e in told
    ]


async def test_an_edit_shows_its_flow_only_to_who_may_see_flows(
    app_session: AppSessionFactory,
) -> None:
    """The diff and staleness read the edited flow: a reader who lost
    `flow:view` since proposing sees the stages, not the flow's own. Held
    through a built-in role: a tenant-defined role cannot carry it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        flow = await _published_flow(db, office, "1.0.0")
        lead = await db.get(m.OrgMember, office.lead.member_id)
        assert lead is not None and lead.role_id is not None
        own_role = lead.role_id
        # The builder's rights and `flow:view`, both through code.
        manager = m.Role(tenant_id=tenant, name="dept_manager", builtin=True, kind="human")
        db.add(manager)
        await db.flush()
        lead.role_id = manager.id
        await db.flush()
        payload = _payload(office)
        payload["flow"]["flowId"] = str(flow.id)
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="lead", tenant_id=tenant, role="member"),
            member=lead,
            session_id=office.lead.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        pid = proposal.id
    lead_headers = _headers(tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=lead_headers)).json()
        flow_part = next(p for p in body["parts"] if p["key"] == "flow")
        assert flow_part["flowId"] == str(flow.id)
        assert flow_part["diff"] is not None
    async with app_session(tenant) as db:
        lead = await db.get(m.OrgMember, office.lead.member_id)
        assert lead is not None
        lead.role_id = own_role
    async with LifespanManager(app), _client(app) as c:
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=lead_headers)).json()
    flow_part = next(p for p in body["parts"] if p["key"] == "flow")
    assert [s["id"] for s in flow_part["stages"]] == ["draft"]
    assert flow_part["flowId"] is None
    assert flow_part["editsFlow"] is True
    assert flow_part["diff"] is None
    assert flow_part["stale"] is False


async def test_a_stage_names_a_department_only_to_who_may_see_it(
    app_session: AppSessionFactory,
) -> None:
    """A lead seated in Buchhaltung alone proposes a handoff to Entwicklung:
    their card does not name Entwicklung; an admin's would."""
    tenant = uuid.uuid4()
    type_name = f"deal.{uuid.uuid4().hex[:6]}"
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        db.add(m.HandoffType(tenant_id=tenant, name=type_name, payload_schema={}))
        await db.flush()
        lead = await db.get(m.OrgMember, office.lead.member_id)
        assert lead is not None
        spec = _payload(office)["flow"]["spec"]
        spec["stages"] = [
            {
                "id": "send",
                "kind": "handoff",
                "handoff": {"type": type_name, "to_department_id": str(office.other_department_id)},
            }
        ]
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="lead", tenant_id=tenant, role="member"),
            member=lead,
            session_id=office.lead.session_id,
            payload={"summary": "Übergabe", "flow": {"spec": spec}},
            now=dt.datetime.now(tz=dt.UTC),
        )
        pid = proposal.id
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=_headers(tenant, "lead"))
        assert card.status_code == 200, card.text
    body = card.json()
    stage = next(p for p in body["parts"] if p["key"] == "flow")["stages"][0]
    assert stage["target"] == "other_department"
    assert stage["handoffType"] == type_name
    assert "Entwicklung" not in json.dumps(body)


async def test_a_new_agent_warns_of_its_hire_approval_before_apply(
    app_session: AppSessionFactory,
) -> None:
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
        pid = (await _propose(db, office, _described_payload(office))).id
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        admin = _headers(tenant, "admin", "org_admin")
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
    writer = next(p for p in body["parts"] if p["key"] == "writer")
    assert writer["warnings"] == ["hire_approval"]


async def test_a_new_agent_warns_of_a_trigger_that_needs_a_login_before_apply(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A brand-new agent has no login a polled event could listen on: apply
    leaves that trigger out (`trigger_needs_login`), so the card says so first."""
    use_kek(monkeypatch)
    tenant = uuid.uuid4()
    source = f"src_{uuid.uuid4().hex[:10]}"
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
    await install_capa(app_session, tenant, source, f"{source}_tools")
    register(
        Polled(tenant, uuid.uuid4(), uuid.uuid4(), source, f"{source}_tools"),
        FakePoller(_never_polled),
    )
    payload = _payload(office)
    payload["agents"][0]["operations"].append(
        {
            "type": "trigger.create",
            "agentRef": "$new",
            "kind": "event",
            "taskText": "Sortier die neue Post.",
            "eventSource": source,
            "eventType": EVENT_TYPE,
            "eventConfig": {"folder": "Orders"},
        }
    )
    async with app_session(tenant) as db:
        pid = (await _propose(db, office, payload)).id
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        admin = _headers(tenant, "admin", "org_admin")
        body = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
    writer = next(p for p in body["parts"] if p["key"] == "writer")
    assert writer["warnings"] == ["trigger_needs_login"]


def _never_polled(*_args: Any) -> PollResult:
    raise AssertionError("not polled in these tests")


async def test_a_new_flows_triggers_are_created_switched_off_on_its_first_publish(
    app_session: AppSessionFactory,
) -> None:
    """The card lists the flow's triggers (one that cannot be created with its
    reason); apply keeps them in the draft; the editor's first publish of the
    draft (`copilotDraftId`) creates them switched off, once."""
    from tests.copilot.test_solution_triggers import _admin_role

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        payload = _payload(office)
        payload["flow"]["triggers"] = [
            {"kind": "cron", "name": "Morgens", "cronExpression": "0 7 * * 1-5"},
            {"kind": "cron", "cronExpression": "nie"},
            {"kind": "agent_run.finished", "eventConfig": {"source_agent_id": "new:writer"}},
        ]
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        pid = proposal.id
    admin = _headers(tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
        flow = next(p for p in card["parts"] if p["key"] == "flow")
        listed = flow["flowTriggers"]
        assert [t["kind"] for t in listed] == ["cron", "cron", "event"]
        assert listed[0]["name"] == "Morgens" and listed[0]["refusal"] is None
        assert "cron" in listed[1]["refusal"]
        assert listed[2]["eventType"] == "agent_run.finished"
        assert listed[2]["source"] == "Angebotsschreiber"
        assert all(t["needs"] is None for t in listed)

        applied = (
            await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        ).json()
        flow = next(p for p in applied["parts"] if p["key"] == "flow")
        statuses = [t["status"] for t in flow["flowTriggers"]]
        assert statuses == ["on_publish", "refused", "on_publish"]
        draft = (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)).json()
        assert [t["kind"] for t in draft["triggers"]] == ["cron", "event"]

        published = await c.post(
            "/api/v1/flows",
            json={"spec": draft["spec"], "copilotDraftId": str(pid)},
            headers=admin,
        )
        assert published.status_code == 201, published.text
        body = published.json()
        assert [t["status"] for t in body["copilotTriggers"]] == ["created", "created"]
        triggers = (await c.get(f"/api/v1/flows/{body['flowId']}/triggers", headers=admin)).json()
        assert len(triggers) == 2 and not any(t["enabled"] for t in triggers)
        writer = applied["created"]["agents"]["writer"]
        finished = next(t for t in triggers if t["kind"] == "event")
        assert finished["source"]["id"] == writer

        # A later publish of the same draft adds none.
        again = await c.post(
            "/api/v1/flows",
            json={
                "spec": {**draft["spec"], "version": "1.0.1"},
                "flowId": body["flowId"],
                "copilotDraftId": str(pid),
            },
            headers=admin,
        )
        assert again.status_code == 201, again.text
        assert again.json()["copilotTriggers"] == []
        card = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)).json()
        flow = next(p for p in card["parts"] if p["key"] == "flow")
        assert [t["status"] for t in flow["flowTriggers"]] == ["created", "refused", "created"]


async def test_the_card_names_no_source_the_proposer_may_not_read(
    app_session: AppSessionFactory,
) -> None:
    """A finished-event on an agent whose runs the lead may not read is
    refused for that, and the card does not name the agent."""
    from oc8.agents.versioning import publish_version
    from oc8.authz.permissions import FLOW, RUN_START, VIEW, perm

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        lead = await db.get(m.OrgMember, office.lead.member_id)
        assert lead is not None and lead.role_id is not None
        for permission in (perm(FLOW, VIEW), RUN_START):
            db.add(m.RolePermission(tenant_id=tenant, role_id=lead.role_id, permission=permission))
        rater = m.Agent(
            tenant_id=tenant, department_id=office.department_id, name="Bewerter", status="idle"
        )
        hidden = m.Agent(
            tenant_id=tenant,
            department_id=office.other_department_id,
            name="Geheimagent",
            status="idle",
        )
        db.add_all([rater, hidden])
        await db.flush()
        await publish_version(db, rater, origin="system")
        payload = {
            "summary": "B",
            "flow": {
                "spec": {
                    "id": f"b-{uuid.uuid4().hex[:6]}",
                    "version": "1.0.0",
                    "trigger": {
                        "event": "deal.opened",
                        "from_department_id": str(office.department_id),
                    },
                    "stages": [
                        {
                            "id": "rate",
                            "kind": "agent",
                            "agent": {
                                "agent_id": str(rater.id),
                                "instruction": "Bewerte",
                                "result_fields": [{"name": "score", "type": "number"}],
                            },
                        }
                    ],
                },
                "triggers": [
                    {
                        "kind": "agent_run.finished",
                        "eventConfig": {"source_agent_id": str(hidden.id)},
                    }
                ],
            },
        }
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="lead", tenant_id=tenant, role="member"),
            member=lead,
            session_id=office.lead.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        pid = proposal.id
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=_headers(tenant, "lead"))
        assert card.status_code == 200, card.text
        flow = next(p for p in card.json()["parts"] if p["key"] == "flow")
        (trigger,) = flow["flowTriggers"]
        assert "may not see" in trigger["refusal"]
        assert trigger["source"] is None
        assert "Geheimagent" not in card.text


async def test_the_card_names_trigger_sources_only_to_who_may_see_them(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proposed by an org admin, nothing refused; read once the same person
    holds only copilot:use: no source agent, source flow or listener is
    named -- by the reader's own reach, whatever the stored refusals say."""
    from oc8.agents.versioning import publish_version
    from oc8.authz.permissions import COPILOT_USE
    from oc8.automation import catalogue
    from tests.copilot.test_solution_triggers import CAPA_EVENT, _admin_role

    real = catalogue.list_installed_automation_events

    async def with_capa(db: Any) -> list[Any]:
        return [*await real(db), CAPA_EVENT]

    monkeypatch.setattr(catalogue, "list_installed_automation_events", with_capa)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        await _admin_role(db, office)
        listener = m.Agent(
            tenant_id=tenant,
            department_id=office.other_department_id,
            name="Horcher",
            status="idle",
        )
        source = m.Agent(
            tenant_id=tenant,
            department_id=office.other_department_id,
            name="Quellagent",
            status="idle",
        )
        db.add_all([listener, source])
        other_flow = m.Flow(tenant_id=tenant, name="Quellflow")
        db.add(other_flow)
        await db.flush()
        await publish_version(db, listener, origin="system")
        payload = {
            "summary": "B",
            "flow": {
                "spec": {
                    "id": f"b-{uuid.uuid4().hex[:6]}",
                    "version": "1.0.0",
                    "trigger": {
                        "event": "deal.opened",
                        "from_department_id": str(office.department_id),
                    },
                    "stages": [
                        {
                            "id": "hear",
                            "kind": "agent",
                            "agent": {
                                "agent_id": str(listener.id),
                                "instruction": "Hör zu",
                                "result_fields": [{"name": "score", "type": "number"}],
                            },
                        }
                    ],
                },
                "triggers": [
                    {
                        "kind": "agent_run.finished",
                        "eventConfig": {"source_agent_id": str(source.id)},
                    },
                    {
                        "kind": "flow_run.finished",
                        "eventConfig": {"source_flow_id": str(other_flow.id)},
                    },
                    {
                        "kind": "event",
                        "eventSource": CAPA_EVENT.source,
                        "eventType": CAPA_EVENT.type,
                        "agentId": str(listener.id),
                    },
                ],
            },
        }
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=payload,
            now=dt.datetime.now(tz=dt.UTC),
        )
        assert proposal.result["flowTriggerRefusals"] == [None, None, None]
        pid = proposal.id
        # The admin now holds a role with nothing but the Copilot.
        role = m.Role(tenant_id=tenant, name=f"only-copilot-{pid.hex[:6]}", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=COPILOT_USE))
        member.role_id = role.id
    admin = _headers(tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        flow = next(p for p in card.json()["parts"] if p["key"] == "flow")
        triggers = flow["flowTriggers"]
        assert [t["refusal"] for t in triggers] == [None, None, None]
        assert [t["source"] for t in triggers] == [None, None, None]
        assert [t["listener"] for t in triggers] == [None, None, None]


async def test_a_flow_toggle_holder_opens_their_departments_draft_only(
    app_session: AppSessionFactory,
) -> None:
    """The lead's seat in Buchhaltung carries the flow toggle: the card lets
    them apply a Buchhaltung flow with a trigger, and the editor opens its
    draft. Once the toggle moves to Entwicklung, the draft -- still owned by
    Buchhaltung -- is refused (403), as publishing it would be."""
    from oc8.agents.versioning import publish_version
    from oc8.authz.permissions import RUN_START

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        lead = await db.get(m.OrgMember, office.lead.member_id)
        assert lead is not None and lead.role_id is not None
        db.add(m.RolePermission(tenant_id=tenant, role_id=lead.role_id, permission=RUN_START))
        seat = (
            await db.execute(
                select(m.OrgMemberDepartment).where(
                    m.OrgMemberDepartment.member_id == lead.id,
                    m.OrgMemberDepartment.department_id == office.department_id,
                )
            )
        ).scalar_one()
        seat.flow_manage = True
        rater = m.Agent(
            tenant_id=tenant, department_id=office.department_id, name="Bewerter", status="idle"
        )
        db.add(rater)
        await db.flush()
        await publish_version(db, rater, origin="system")
        payload = _payload(office)
        flow = payload["flow"]
        flow["spec"]["stages"][0]["agent"]["agent_id"] = str(rater.id)
        flow["triggers"] = [{"kind": "cron", "name": "Morgens", "cronExpression": "0 7 * * 1-5"}]
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="lead", tenant_id=tenant, role="member"),
            member=lead,
            session_id=office.lead.session_id,
            payload={"summary": "Angebote", "flow": flow},
            now=dt.datetime.now(tz=dt.UTC),
        )
        pid = proposal.id
    headers = _headers(tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=headers)).json()
        (part,) = card["parts"]
        assert part["key"] == "flow" and part["allowed"] is True, part
        assert [t.get("needs") for t in part["flowTriggers"]] == [None]
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=headers, json={})
        assert applied.status_code == 200, applied.text
        draft = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=headers)
        assert draft.status_code == 200, draft.text

        async with app_session(tenant) as db:
            seat = (
                await db.execute(
                    select(m.OrgMemberDepartment).where(
                        m.OrgMemberDepartment.member_id == office.lead.member_id
                    )
                )
            ).scalar_one()
            seat.flow_manage = False
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=office.lead.member_id,
                    department_id=office.other_department_id,
                    seat_role="dept_viewer",
                    flow_manage=True,
                )
            )
        refused = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=headers)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["error"] == "flow_department_forbidden"
