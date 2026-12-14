"""The flow API with agent and approval stages: who may publish and start a
flow that runs agents, what a run shows of its stages, how cancel and archive
withdraw the work a run still has open, and the one notification a starter
gets when the run ends."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.collab import flow_agent_stage, flow_approval_stage
from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY, stage_state
from oc8.collab.flow_engine import FLOW_CANCELLED_KIND
from oc8.config import get_settings
from oc8.main import create_app
from oc8.runtime.states import RunState
from tests.batches.test_end_to_end import _says, _Scripted
from tests.collab.test_flow_agent_stage import _execute, _set_context, _stage_run, _transition
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

_ROLES = {"anna": "operator", "bert": "operator", "root": "org_admin"}


@dataclass(frozen=True)
class _World:
    tenant: uuid.UUID
    agent: uuid.UUID
    department: uuid.UUID
    anna: uuid.UUID
    root: uuid.UUID
    personal: uuid.UUID  # anna's personal department
    private_agent: uuid.UUID  # an agent of anna's personal department


def _h(world: _World, subject: str) -> dict[str, str]:
    token = get_identity_provider().mint(
        tenant_id=world.tenant, subject=subject, role=_ROLES[subject]
    )
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _world(app_session: AppSessionFactory) -> _World:
    """A published agent everyone reaches; `anna` (operator) and `root` (org
    admin). Anna owns a personal department with an agent nobody else
    reaches."""
    built = await _make_agent(app_session, status="idle", name="Rater")
    tenant = built.tenant_id
    async with app_session(tenant) as db:
        ids: dict[str, uuid.UUID] = {}
        for subject in ("anna", "root"):
            member = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=subject_uuid_for(subject),
                display_name=subject.title(),
            )
            db.add(member)
            await db.flush()
            ids[subject] = member.id
        personal = m.Department(
            tenant_id=tenant,
            name="Anna",
            frame={"closed": True},
            kind="personal",
            owner_member_id=ids["anna"],
        )
        db.add(personal)
        await db.flush()
        private = m.Agent(tenant_id=tenant, department_id=personal.id, name="Pia", status="idle")
        db.add(private)
        await db.flush()
        from oc8.agents.versioning import publish_version

        await publish_version(db, private, origin="system")
    return _World(
        tenant=tenant,
        agent=built.id,
        department=built.department_id,
        anna=ids["anna"],
        root=ids["root"],
        personal=personal.id,
        private_agent=private.id,
    )


def _agent_stage(stage_id: str, agent_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "agent",
        "agent": {
            "agent_id": str(agent_id),
            "instruction": "Rate {{customer}}",
            "result_fields": [{"name": "amount", "type": "number"}],
        },
        **extra,
    }


def _approval_stage(stage_id: str, dept_id: uuid.UUID, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": str(dept_id), "title": "Approve {{customer}}"},
        **extra,
    }


def _spec(world: _World, *stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"deals-{uuid.uuid4().hex[:8]}",
        "version": "1.0.0",
        "trigger": {"event": "deal.opened", "from_department_id": str(world.department)},
        "stages": list(stages),
    }


async def _publish(client: AsyncClient, world: _World, spec: dict[str, Any]) -> dict[str, Any]:
    pub = await client.post("/api/v1/flows", json={"spec": spec}, headers=_h(world, "root"))
    assert pub.status_code == 201, pub.text
    return dict(pub.json())


async def _stored_version(
    app_session: AppSessionFactory, world: _World, spec: dict[str, Any]
) -> str:
    """A version written straight to storage: what publishing it today would
    refuse can still exist (published before an agent became unreachable)."""
    async with app_session(world.tenant) as db:
        flow = m.Flow(tenant_id=world.tenant, name=spec["id"])
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=world.tenant,
            flow_id=flow.id,
            semver="1.0.0",
            spec=spec,
            artifact_hash=b"\x00" * 32,
        )
        db.add(version)
        await db.flush()
        flow.current_version_id = version.id
        return str(version.id)


async def _start(
    client: AsyncClient, world: _World, version_id: str, subject: str = "root", **context: Any
) -> Any:
    resp = await client.post(
        f"/api/v1/flow-versions/{version_id}/start",
        json={"context": {"customer": "ACME", **context}},
        headers=_h(world, subject),
    )
    await flow_approval_stage.wait_idle()
    return resp


async def _flow_run(app_session: AppSessionFactory, world: _World, run_id: str) -> m.FlowRun:
    async with app_session(world.tenant) as db:
        run = await db.get(m.FlowRun, uuid.UUID(run_id))
        assert run is not None
        return run


async def _run_count(app_session: AppSessionFactory, world: _World) -> int:
    async with app_session(world.tenant) as db:
        return int(await db.scalar(select(func.count()).select_from(m.FlowRun)) or 0)


async def _notes(app_session: AppSessionFactory, world: _World) -> list[m.MemberNotification]:
    async with app_session(world.tenant) as db:
        rows = await db.execute(
            select(m.MemberNotification).where(m.MemberNotification.kind == "flow.finished")
        )
        return list(rows.scalars().all())


# ------------------------------------------------------------------ rights


async def test_publish_refused_without_start_reach_on_agent_stage(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with _http() as client:
        refused = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _agent_stage("rate", world.private_agent))},
            headers=_h(world, "root"),
        )
        assert refused.status_code == 403, refused.text
        (entry,) = refused.json()["detail"]["agents"]
        assert entry["agentId"] == str(world.private_agent)
        assert "Pia" in entry["reason"]
        await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))


async def test_start_refused_listing_unreachable_agents(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    version_id = await _stored_version(
        app_session,
        world,
        _spec(
            world,
            _agent_stage("rate", world.agent),
            _agent_stage("check", world.private_agent, after="rate.completed"),
        ),
    )
    async with _http() as client:
        refused = await _start(client, world, version_id)
    assert refused.status_code == 403, refused.text
    agents = refused.json()["detail"]["agents"]
    assert [a["agentId"] for a in agents] == [str(world.private_agent)]
    assert await _run_count(app_session, world) == 0


async def test_publish_and_start_refuse_personal_or_deleted_approval_department(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        gone = m.Department(tenant_id=world.tenant, name="Gone", frame={})
        db.add(gone)
        await db.flush()
        gone_id = gone.id
    for dept in (world.personal, gone_id, uuid.uuid4()):
        if dept == gone_id:
            async with app_session(world.tenant) as db:
                row = await db.get(m.Department, gone_id)
                assert row is not None
                row.deleted_at = func.now()
        spec = _spec(world, _approval_stage("ok", dept))
        async with _http() as client:
            refused = await client.post(
                "/api/v1/flows", json={"spec": spec}, headers=_h(world, "root")
            )
            assert refused.status_code == 400, refused.text
            assert refused.json()["detail"]["stages"][0]["stageId"] == "ok"
            started = await _start(client, world, await _stored_version(app_session, world, spec))
            assert started.status_code == 400, started.text
    assert await _run_count(app_session, world) == 0


async def test_start_records_started_by(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))
        started = await _start(client, world, pub["id"])
    assert started.status_code == 201, started.text
    body = started.json()
    assert body["startedBy"] == str(world.root)
    assert not any(key.startswith("__") for key in body["context"])
    run = await _flow_run(app_session, world, body["id"])
    assert run.started_by == world.root
    assert run.context[STARTER_TOKEN_ROLE_KEY] == "org_admin"


async def test_start_overwrites_client_supplied_starter_token_role(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))
        started = await _start(
            client, world, pub["id"], subject="anna", **{STARTER_TOKEN_ROLE_KEY: "org_admin"}
        )
    assert started.status_code == 201, started.text
    run = await _flow_run(app_session, world, started.json()["id"])
    assert run.started_by == world.anna
    assert run.context[STARTER_TOKEN_ROLE_KEY] == "operator"


async def test_start_strips_reserved_keys(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))
        started = await _start(
            client,
            world,
            pub["id"],
            __handoff_stage={"x": "rate"},
            __anything=1,
            stages={"rate": {"status": "completed", "result": {"amount": 1}}},
        )
    assert started.status_code == 201, started.text
    run = await _flow_run(app_session, world, started.json()["id"])
    assert "__handoff_stage" not in run.context
    assert "__anything" not in run.context
    assert stage_state(run, "rate")["status"] == "running"
    assert "result" not in stage_state(run, "rate")
    assert run.context["customer"] == "ACME"


# ------------------------------------------------------------------ view


async def test_run_dto_lists_stage_states_and_results(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(
        world,
        _agent_stage("rate", world.agent),
        _approval_stage("ok", world.department, after="rate.completed"),
        _agent_stage("later", world.agent, after="ok.approved"),
    )
    spec["stages"][2]["agent"].update(retries=2, timeout_minutes=15)
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        agent_run = await _stage_run(app_session, run, "rate")
        await _set_context(app_session, agent_run, result={"amount": 7})
        await _transition(app_session, agent_run, RunState.RUNNING, RunState.DONE)
        await flow_approval_stage.wait_idle()
        got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, "root"))
    assert got.status_code == 200, got.text
    stages = {s["id"]: s for s in got.json()["stages"]}
    assert [s["id"] for s in got.json()["stages"]] == ["rate", "ok", "later"]
    assert stages["rate"]["kind"] == "agent"
    assert stages["rate"]["status"] == "completed"
    assert stages["rate"]["result"] == {"amount": 7}
    assert stages["rate"]["runId"] == str(agent_run.id)
    assert stages["rate"]["agentId"] == str(world.agent)
    assert stages["ok"]["agentId"] is None
    assert stages["rate"]["gate"] is None
    assert stages["rate"]["firedAt"]
    assert stages["ok"]["status"] == "waiting"
    assert stages["ok"]["approvalId"]
    assert stages["ok"]["after"] == "rate.completed"
    assert stages["later"]["status"] == "pending"
    assert stages["later"]["result"] is None
    # Retry settings come from the spec; the attempt once the stage fired.
    assert (stages["rate"]["attempt"], stages["rate"]["retries"]) == (1, 0)
    assert stages["rate"]["timeoutMinutes"] is None
    assert (stages["later"]["retries"], stages["later"]["timeoutMinutes"]) == (2, 15)
    assert stages["later"]["attempt"] is None
    assert stages["rate"]["lastAttemptError"] is None
    assert stages["ok"]["retries"] is None and stages["ok"]["attempt"] is None
    assert got.json()["status"] == "running"
    assert got.json()["startedBy"] == str(world.root)


async def test_run_dto_returns_why_an_agent_stage_failed(app_session: AppSessionFactory) -> None:
    from oc8.modelrouter.sampling import budget_exhausted_message

    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", world.agent))
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        agent_run = await _stage_run(app_session, run, "rate")
        await _set_context(app_session, agent_run, output=budget_exhausted_message(8192))
        await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)
        got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, "root"))
    assert got.status_code == 200, got.text
    rate = {s["id"]: s for s in got.json()["stages"]}["rate"]
    assert rate["status"] == "failed"
    assert rate["failure"] == {"code": "answer_budget", "tokens": 8192}
    assert "8,192" in rate["error"]
    assert rate["lastAttemptFailure"] is None


async def test_run_dto_shows_how_approval_stages_were_decided(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(
        world,
        _approval_stage("yes", world.department),
        _approval_stage("late", world.department),
        _approval_stage("never", world.department, after="yes.rejected"),
    )
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        decided = await client.post(
            f"/api/v1/approvals/{stage_state(run, 'yes')['approval_id']}/decision",
            json={"decision": "approve", "reason": "Budget is fine"},
            headers=_h(world, "root"),
        )
        assert decided.status_code == 200, decided.text
        await flow_approval_stage.wait_idle()
        late_id = uuid.UUID(stage_state(run, "late")["approval_id"])
        async with app_session(world.tenant) as db:
            await db.execute(
                update(m.ApprovalRequest)
                .where(m.ApprovalRequest.id == late_id)
                .values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
            )
        async with app_session(world.tenant) as db:
            await flow_approval_stage.expire_due_flow_approvals(db)
        await flow_approval_stage.wait_idle()
        got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, "root"))
    assert got.status_code == 200, got.text
    stages = {s["id"]: s for s in got.json()["stages"]}
    yes, late, never = stages["yes"], stages["late"], stages["never"]
    assert yes["status"] == "approved"
    assert yes["decision"] == "approved"
    assert yes["decidedBy"] == "Root"
    assert yes["decidedAt"]
    assert yes["decisionNote"] == "Budget is fine"
    # Nobody decided an expired card: it ran out, and the stage reads rejected.
    assert late["status"] == "rejected"
    assert late["decision"] == "expired"
    assert late["decidedBy"] is None
    assert late["decidedAt"]
    assert late["decisionNote"] is None
    # A stage that never raised a card says nothing of a decision.
    assert never["decision"] is None
    assert never["decidedBy"] is None
    assert never["decidedAt"] is None
    assert never["decisionNote"] is None


async def test_run_dto_shows_a_decision_only_to_who_may_see_the_card(
    app_session: AppSessionFactory,
) -> None:
    from oc8.authz.permissions import SEAT_APPROVER

    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        bert = m.OrgMember(
            tenant_id=world.tenant,
            subject="bert",
            subject_uuid=subject_uuid_for("bert"),
            display_name="Bert",
        )
        db.add(bert)
        await db.flush()
        # Bert approves for the stage's department; Anna (an operator) holds
        # `flow:view` but no seat there and no `approval:view_any`.
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=bert.id,
                department_id=world.department,
                seat_role=SEAT_APPROVER,
            )
        )
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _approval_stage("ok", world.department)))
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        decided = await client.post(
            f"/api/v1/approvals/{stage_state(run, 'ok')['approval_id']}/decision",
            json={"decision": "reject", "reason": "Too expensive"},
            headers=_h(world, "bert"),
        )
        assert decided.status_code == 200, decided.text
        await flow_approval_stage.wait_idle()
        seen = {}
        for subject in ("anna", "bert", "root"):
            got = await client.get(f"/api/v1/flow-runs/{run.id}", headers=_h(world, subject))
            assert got.status_code == 200, got.text
            (seen[subject],) = [s for s in got.json()["stages"] if s["id"] == "ok"]
            listed = await client.get("/api/v1/flow-runs", headers=_h(world, subject))
            assert listed.status_code == 200, listed.text
            (in_list,) = [r for r in listed.json() if r["id"] == str(run.id)]
            assert in_list["stages"][0] == seen[subject]
    # The stage's status is the flow run's own and shows to every reader.
    assert {s["status"] for s in seen.values()} == {"rejected"}
    for subject in ("bert", "root"):
        assert seen[subject]["decision"] == "rejected"
        assert seen[subject]["decidedBy"] == "Bert"
        assert seen[subject]["decidedAt"]
        assert seen[subject]["decisionNote"] == "Too expensive"
    # The card itself is not Anna's to read.
    anna = seen["anna"]
    assert (anna["decision"], anna["decidedBy"], anna["decidedAt"], anna["decisionNote"]) == (
        None,
        None,
        None,
        None,
    )


async def test_run_list_reads_every_runs_decisions_in_one_query(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import flows as flows_api

    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _approval_stage("ok", world.department)))
        run_ids = []
        for note in ("first", "second"):
            started = await _start(client, world, pub["id"])
            run = await _flow_run(app_session, world, started.json()["id"])
            decided = await client.post(
                f"/api/v1/approvals/{stage_state(run, 'ok')['approval_id']}/decision",
                json={"decision": "approve", "reason": note},
                headers=_h(world, "root"),
            )
            assert decided.status_code == 200, decided.text
            await flow_approval_stage.wait_idle()
            run_ids.append(str(run.id))
        calls: list[int] = []
        real = flows_api.decided_flow_cards

        async def counted(db: Any, approval_ids: Any, *, actor: Any) -> Any:
            calls.append(len(approval_ids))
            return await real(db, approval_ids, actor=actor)

        monkeypatch.setattr(flows_api, "decided_flow_cards", counted)
        listed = await client.get("/api/v1/flow-runs", headers=_h(world, "root"))
    assert listed.status_code == 200, listed.text
    notes = {r["id"]: r["stages"][0]["decisionNote"] for r in listed.json()}
    assert [notes[i] for i in run_ids] == ["first", "second"]
    # One query for every run's cards, not one per run.
    assert calls == [2]


async def test_flow_list_names_the_current_version(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))
        listed = await client.get("/api/v1/flows", headers=_h(world, "root"))
    assert listed.status_code == 200, listed.text
    (flow,) = [f for f in listed.json() if f["id"] == pub["flowId"]]
    # What the page starts a run of.
    assert flow["versionId"] == pub["id"]


async def test_startable_agents_lists_only_what_a_stage_may_run(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        draft = m.Agent(
            tenant_id=world.tenant, department_id=world.department, name="Draft", status="idle"
        )
        plugin = m.Agent(
            tenant_id=world.tenant,
            department_id=world.department,
            name="Plugged",
            status="idle",
            runtime_ref="plugin:somewhere",
        )
        archived = m.Agent(
            tenant_id=world.tenant,
            department_id=world.department,
            name="Gone",
            status="idle",
            deleted_at=dt.datetime.now(dt.UTC),
        )
        db.add_all([draft, plugin, archived])
        await db.flush()
        from oc8.agents.versioning import publish_version

        await publish_version(db, plugin, origin="system")
        await publish_version(db, archived, origin="system")
    async with _http() as client:
        got = await client.get("/api/v1/flows/startable-agents", headers=_h(world, "root"))
        refused = await client.get("/api/v1/flows/startable-agents", headers=_h(world, "anna"))
    assert got.status_code == 200, got.text
    # Not the draft (unpublished), the plugin runtime, the archived agent, nor
    # Pia: a personal agent of Anna's that root may not start.
    assert got.json() == [
        {"id": str(world.agent), "name": "Rater", "departmentId": str(world.department)}
    ]
    # Only flow authors need the list.
    assert refused.status_code == 403, refused.text


async def _published_agents(
    app_session: AppSessionFactory, world: _World, department: uuid.UUID, *names: str
) -> None:
    from oc8.agents.versioning import publish_version

    async with app_session(world.tenant) as db:
        for name in names:
            agent = m.Agent(tenant_id=world.tenant, department_id=department, name=name)
            agent.status = "idle"
            db.add(agent)
            await db.flush()
            await publish_version(db, agent, origin="system")


async def _startable(client: AsyncClient, world: _World, query: str = "") -> list[str]:
    got = await client.get(f"/api/v1/flows/startable-agents{query}", headers=_h(world, "root"))
    assert got.status_code == 200, got.text
    return [a["name"] for a in got.json()]


async def test_startable_agents_searches_by_name_in_order(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    await _published_agents(app_session, world, world.department, "Writer", "rate checker")
    async with _http() as client:
        everyone = await _startable(client, world)
        matched = await _startable(client, world, "?q=RATE")
        literal = await _startable(client, world, "?q=%25")
    # Ordered by name, case aside; Pia (Anna's personal agent) is out of
    # root's reach.
    assert everyone == ["rate checker", "Rater", "Writer"]
    # A case-insensitive name contains.
    assert matched == ["rate checker", "Rater"]
    # A `%` is a character to look for, not a wildcard.
    assert literal == []


async def test_startable_agents_honours_and_caps_the_limit(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    await _published_agents(app_session, world, world.department, *(f"B{i:03}" for i in range(4)))
    async with _http() as client:
        two = await _startable(client, world, "?limit=2")
        too_many = await client.get(
            "/api/v1/flows/startable-agents?limit=201", headers=_h(world, "root")
        )
        most = await _startable(client, world, "?limit=200")
    assert two == ["B000", "B001"]
    assert too_many.status_code == 422, too_many.text
    assert most == ["B000", "B001", "B002", "B003", "Rater"]


async def test_startable_agents_refused_ones_never_shorten_a_page(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    # Sorted ahead of every startable agent: many Root may not start (Anna's
    # personal department), then the startable ones.
    await _published_agents(app_session, world, world.personal, *(f"A{i:03}" for i in range(120)))
    await _published_agents(app_session, world, world.department, "C1", "C2", "C3")
    async with _http() as client:
        page = await _startable(client, world, "?limit=3")
        searched = await _startable(client, world, "?q=c&limit=2")
    assert page == ["C1", "C2", "C3"]
    assert searched == ["C1", "C2"]


async def test_startable_agents_sql_matches_the_start_rules(
    app_session: AppSessionFactory,
) -> None:
    """The SQL filter of `startable_agent_rows` and the per-agent rules every
    other start door asks (`agent_runnable_in`, `runtime_supports_rehearsal`)
    agree on a mixed set, for an every-agent and a departmental reach."""
    from oc8.agents.repo import agent_runnable_in, start_reach
    from oc8.agents.versioning import publish_version
    from oc8.api.v1.flows import startable_agent_rows
    from oc8.authz.authority import authority_for_member
    from oc8.authz.permissions import RUN_START
    from oc8.authz.scope import scope_for_member
    from oc8.runtime.registry import runtime_supports_rehearsal

    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        other = m.Department(tenant_id=world.tenant, name="Elsewhere")
        db.add(other)
        await db.flush()
        # Cara may start runs only through her seat in the agents'
        # department: a departmental reach, none in `other`.
        role = m.Role(tenant_id=world.tenant, name="starter", kind="human")
        db.add(role)
        await db.flush()
        db.add(m.RolePermission(tenant_id=world.tenant, role_id=role.id, permission=RUN_START))
        cara = m.OrgMember(
            tenant_id=world.tenant,
            subject="cara",
            subject_uuid=subject_uuid_for("cara"),
            display_name="Cara",
            role_id=role.id,
        )
        db.add(cara)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=world.tenant,
                member_id=cara.id,
                department_id=world.department,
                seat_role="dept_viewer",
            )
        )
        made: list[tuple[str, dict[str, Any], bool]] = [
            ("Ok", {}, True),
            ("Draft", {}, False),
            ("Plugged", {"runtime_ref": "plugin:somewhere"}, True),
            ("Blank runtime", {"runtime_ref": ""}, True),
            ("In process", {"runtime_ref": "builtin:in-process"}, True),
            ("Isolated", {"runtime_ref": "builtin:isolated"}, True),
            ("Hiring", {}, True),
            ("Gone", {"deleted_at": dt.datetime.now(dt.UTC)}, True),
            ("Copilot", {"is_tenant_assistant": True}, True),
            ("Far", {"department_id": other.id}, True),
        ]
        for name, fields, published in made:
            agent = m.Agent(
                tenant_id=world.tenant,
                name=name,
                **{"department_id": world.department, "status": "idle", **fields},
            )
            db.add(agent)
            await db.flush()
            if published:
                await publish_version(db, agent, origin="system")
            if name == "Hiring":
                # Published once, then put up for hire approval again.
                agent.status = "pending_approval"
                await db.flush()
    seen: dict[str, list[str]] = {}
    departmental: dict[str, bool] = {}
    for subject, token_role in (("root", "org_admin"), ("anna", "operator"), ("cara", None)):
        async with app_session(world.tenant) as db:
            member = (
                await db.execute(select(m.OrgMember).where(m.OrgMember.subject == subject))
            ).scalar_one()
            reach = await start_reach(
                db,
                authority=await authority_for_member(db, member, token_role=token_role),
                scope=await scope_for_member(db, member, token_role=token_role),
            )
            departmental[subject] = not reach.every_agent
            got = await startable_agent_rows(
                db, tenant_id=world.tenant, reach=reach, q="", limit=200
            )
            everyone = (await db.execute(select(m.Agent))).scalars().all()
            expected = [
                a
                for a in everyone
                if a.current_version_id is not None
                and not a.is_tenant_assistant
                and agent_runnable_in(reach, a)
                and await runtime_supports_rehearsal(db, a)
            ]
            expected.sort(key=lambda a: (a.name.lower(), a.name))
        assert [a.name for a in got] == [a.name for a in expected], subject
        seen[subject] = [a.name for a in got]
    # Root and Anna reach every department but somebody else's personal
    # one; Cara only her seat's department.
    assert seen["root"] == ["Blank runtime", "Far", "In process", "Isolated", "Ok", "Rater"]
    assert seen["cara"] == ["Blank runtime", "In process", "Isolated", "Ok", "Rater"]
    assert departmental == {"root": False, "anna": False, "cara": True}


async def test_tenant_assistant_is_never_an_agent_stage(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        assistant = m.Agent(
            tenant_id=world.tenant,
            department_id=world.department,
            name="Copilot",
            status="idle",
            is_tenant_assistant=True,
        )
        db.add(assistant)
        await db.flush()
        from oc8.agents.versioning import publish_version

        await publish_version(db, assistant, origin="system")
    async with _http() as client:
        refused = await client.post(
            "/api/v1/flows",
            json={"spec": _spec(world, _agent_stage("ask", assistant.id))},
            headers=_h(world, "root"),
        )
        listed = await client.get("/api/v1/flows/startable-agents", headers=_h(world, "root"))
    # An org admin reaches every agent, the assistant included, yet the spec
    # rules it out: it may not run as a flow stage.
    assert refused.status_code == 403, refused.text
    (entry,) = refused.json()["detail"]["agents"]
    assert entry["agentId"] == str(assistant.id)
    assert "assistant cannot run as a flow stage" in entry["reason"]
    assert listed.status_code == 200, listed.text
    assert [a["name"] for a in listed.json()] == ["Rater"]


# --------------------------------------------------------- cancel / archive


async def test_cancel_ends_waiting_agent_stage_and_fires_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent.engine.get_model_router", lambda: _Scripted([_says("x")]))
    monkeypatch.setattr(get_settings(), "agent_isolation", False, raising=False)
    world = await _world(app_session)
    spec = _spec(
        world,
        _agent_stage("rate", world.agent),
        _agent_stage("later", world.agent, after=["rate.completed", "rate.failed"]),
    )
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        agent_run = await _stage_run(app_session, run, "rate")
        await _transition(app_session, agent_run, RunState.RUNNING, RunState.WAITING_FOR_INPUT)
        async with app_session(world.tenant) as db:
            question = m.Clarification(
                tenant_id=world.tenant,
                run_id=agent_run.id,
                agent_id=agent_run.agent_id,
                question="Which customer?",
            )
            db.add(question)
            await db.flush()
            question_id = question.id

        cancelled = await client.post(
            f"/api/v1/flow-runs/{run.id}/cancel", headers=_h(world, "root")
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        await flow_approval_stage.wait_idle()

    async with app_session(world.tenant) as db:
        stop = (
            await db.execute(
                select(m.RunCancellation).where(m.RunCancellation.run_id == agent_run.id)
            )
        ).scalar_one()
        assert stop.cancellation_kind == FLOW_CANCELLED_KIND
        closed = await db.get(m.Clarification, question_id)
        assert closed is not None and closed.status == "answered"
        woken = await db.get(m.AgentRun, agent_run.id)
        assert woken is not None and woken.state == RunState.QUEUED.value

    await _execute(woken)
    async with app_session(world.tenant) as db:
        ended = await db.get(m.AgentRun, agent_run.id)
        assert ended is not None and ended.state == RunState.INTERRUPTED.value
    run = await _flow_run(app_session, world, str(run.id))
    assert run.status == "cancelled"
    assert stage_state(run, "rate")["status"] == "skipped"
    assert stage_state(run, "later") == {}
    async with app_session(world.tenant) as db:
        runs = await db.scalar(
            select(func.count()).select_from(m.AgentRun).where(m.AgentRun.agent_id == world.agent)
        )
    assert runs == 1
    assert await _notes(app_session, world) == []


async def test_archive_expires_open_flow_approvals(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(
        world,
        _approval_stage("ok", world.department),
        _agent_stage("rate", world.agent, after="ok.rejected"),
    )
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
        run = await _flow_run(app_session, world, started.json()["id"])
        card_id = uuid.UUID(stage_state(run, "ok")["approval_id"])
        archived = await client.post(
            f"/api/v1/flows/{pub['flowId']}/archive", headers=_h(world, "root")
        )
        assert archived.status_code == 200, archived.text
        await flow_approval_stage.wait_idle()
    async with app_session(world.tenant) as db:
        card = await db.get(m.ApprovalRequest, card_id)
        assert card is not None and card.status == "expired"
    run = await _flow_run(app_session, world, str(run.id))
    assert run.status == "cancelled"
    # The expiry recorded nothing back: `rate` would fire on `ok.rejected`.
    assert stage_state(run, "ok")["status"] == "skipped"
    assert stage_state(run, "rate") == {}


async def test_unhandled_failure_withdraws_open_stages(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    spec = _spec(world, _agent_stage("rate", world.agent), _approval_stage("ok", world.department))
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
    run = await _flow_run(app_session, world, started.json()["id"])
    card_id = uuid.UUID(stage_state(run, "ok")["approval_id"])
    agent_run = await _stage_run(app_session, run, "rate")
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.FAILED)
    await flow_approval_stage.wait_idle()
    run = await _flow_run(app_session, world, str(run.id))
    assert run.status == "failed"
    assert stage_state(run, "ok")["status"] == "skipped"
    async with app_session(world.tenant) as db:
        card = await db.get(m.ApprovalRequest, card_id)
        assert card is not None and card.status == "expired"


async def test_unhandled_failure_cancels_running_agent_stage(
    app_session: AppSessionFactory,
) -> None:
    world = await _world(app_session)
    spec = _spec(world, _approval_stage("ok", world.department), _agent_stage("rate", world.agent))
    async with _http() as client:
        pub = await _publish(client, world, spec)
        started = await _start(client, world, pub["id"])
    run = await _flow_run(app_session, world, started.json()["id"])
    agent_run = await _stage_run(app_session, run, "rate")
    # The card vanishes: the sweep fails its stage, which nothing handles.
    async with app_session(world.tenant) as db:
        card = await db.get(m.ApprovalRequest, uuid.UUID(stage_state(run, "ok")["approval_id"]))
        assert card is not None
        await db.delete(card)
    async with app_session(world.tenant) as db:
        await flow_approval_stage.sweep_flow_approval_stages(db)
    run = await _flow_run(app_session, world, str(run.id))
    assert run.status == "failed"
    assert stage_state(run, "rate")["status"] == "skipped"
    async with app_session(world.tenant) as db:
        stop = (
            await db.execute(
                select(m.RunCancellation).where(m.RunCancellation.run_id == agent_run.id)
            )
        ).scalar_one()
        assert stop.cancellation_kind == FLOW_CANCELLED_KIND


# ------------------------------------------------------------ notification


async def test_one_flow_finished_notification(app_session: AppSessionFactory) -> None:
    world = await _world(app_session)
    async with _http() as client:
        pub = await _publish(client, world, _spec(world, _agent_stage("rate", world.agent)))
        flow_name = pub["name"]
        done = await _start(client, world, pub["id"])
        failed = await _start(client, world, pub["id"])
    done_run = await _flow_run(app_session, world, done.json()["id"])
    agent_run = await _stage_run(app_session, done_run, "rate")
    await _set_context(app_session, agent_run, result={"amount": 7})
    await _transition(app_session, agent_run, RunState.RUNNING, RunState.DONE)
    # A sweep after the end finds nothing to record and sends nothing more.
    async with app_session(world.tenant) as db:
        await flow_agent_stage.sweep_flow_agent_stages(db)

    (note,) = await _notes(app_session, world)
    assert note.member_id == world.root
    assert note.subject_id == done_run.id
    assert flow_name in note.title["en"] and "completed" in note.title["en"]
    assert flow_name in note.title["de"]
    # The link opens this run on the Flows page.
    assert note.link == f"/flows?runId={done_run.id}"

    failed_run = await _flow_run(app_session, world, failed.json()["id"])
    failing = await _stage_run(app_session, failed_run, "rate")
    await _transition(app_session, failing, RunState.RUNNING, RunState.FAILED)
    notes = {n.subject_id: n for n in await _notes(app_session, world)}
    assert len(notes) == 2
    failed_note = notes[failed_run.id]
    assert "failed" in failed_note.title["en"]
    assert "rate" in failed_note.body["en"] and "rate" in failed_note.body["de"]
