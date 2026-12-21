"""The flow engine's stage state machine: outcomes, skips, any-of and all-of
joins, a defined run end, and rejected handoffs that no longer hang."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.collab import flow_engine
from oc8.collab.flow_context import stage_state
from oc8.collab.flow_engine import (
    FlowError,
    on_handoff_completed,
    record_outcome,
    stages_by_outcome,
    start_flow_run,
)
from oc8.collab.flow_spec import FlowSpec, Stage, parse_flow_spec
from oc8.collab.handoff import create_handoff_type
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.factories import flow_owner_department

TENANT = uuid.UUID(str(ACME_TENANT_ID))
#: A live department: publishing refuses a flow whose owning department
#: (`trigger.from_department_id`) does not exist.
DEPT = str(uuid.uuid5(TENANT, "tests/flow-owner"))


@pytest.fixture(autouse=True)
async def _flow_owner(app_session: AppSessionFactory) -> None:
    await flow_owner_department(app_session, TENANT)


def _agent(stage_id: str, **extra: Any) -> dict[str, Any]:
    body = {
        "agent_id": str(uuid.uuid4()),
        "instruction": "Work on {{customer}}",
        "result_fields": [{"name": "amount", "type": "number"}],
    }
    return {"id": stage_id, "kind": "agent", "agent": body, **extra}


def _approval(stage_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": stage_id,
        "kind": "approval",
        "approval": {"department_id": DEPT, "title": "Go?"},
        **extra,
    }


def _spec(*stages: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"flow-{uuid.uuid4().hex[:8]}",
        "version": "1.0.0",
        "trigger": {"event": "x.happened", "from_department_id": DEPT},
        "stages": list(stages),
    }


@pytest.fixture
def fired(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Fake agent and approval firers that only record which stage fired."""
    calls: list[str] = []

    async def fake(db: Any, run: m.FlowRun, spec: FlowSpec, stage: Stage) -> None:
        calls.append(stage.id)

    monkeypatch.setitem(flow_engine.FIRERS, "agent", fake)
    monkeypatch.setitem(flow_engine.FIRERS, "approval", fake)
    return calls


async def _start(db: Any, spec_dict: dict[str, Any], **context: Any) -> m.FlowRun:
    version = m.FlowVersion(
        tenant_id=TENANT,
        flow_id=uuid.uuid4(),
        semver="1.0.0",
        spec=spec_dict,
        artifact_hash=b"\x00" * 32,
    )
    db.add(version)
    await db.flush()
    return await start_flow_run(
        db,
        tenant_id=TENANT,
        flow_version=version,
        spec=parse_flow_spec(spec_dict),
        context=context,
    )


def _status(run: m.FlowRun, stage_id: str) -> str | None:
    return stage_state(run, stage_id).get("status")


async def test_after_all_only_stage_does_not_fire_at_start(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b", after=["a.completed"]),
        _agent("j", after_all=["a.completed"]),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        assert fired == ["a"]
        assert _status(run, "a") == "running"
        assert _status(run, "b") is None and _status(run, "j") is None
        assert run.status == "running"


async def test_any_of_after_fires_on_first_matching_outcome(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b"),
        _agent("c", after=["a.completed", "b.completed"]),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        assert sorted(fired) == ["a", "b"]
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="completed")
        assert fired.count("c") == 1 and _status(run, "c") == "running"
        # a repeated outcome for a settled stage is ignored
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="failed")
        assert _status(run, "a") == "completed"
        await record_outcome(db, flow_run_id=run.id, stage_id="b", outcome="completed")
        assert fired.count("c") == 1
        await record_outcome(db, flow_run_id=run.id, stage_id="c", outcome="completed")
        assert run.status == "completed"
        assert stages_by_outcome(run) == {"a.completed", "b.completed", "c.completed"}


async def test_join_fires_once_when_both_branches_finish_together(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b"),
        _agent("j", after_all=["a.completed", "b.completed"]),
    )
    async with app_session(TENANT) as db:
        run_id = (await _start(db, spec)).id

    async def finish(stage_id: str) -> None:
        async with app_session(TENANT) as db:
            await record_outcome(db, flow_run_id=run_id, stage_id=stage_id, outcome="completed")

    await asyncio.gather(finish("a"), finish("b"))

    assert fired.count("j") == 1
    async with app_session(TENANT) as db:
        run = await db.get(m.FlowRun, run_id)
        assert run is not None
        assert _status(run, "a") == "completed" and _status(run, "b") == "completed"
        assert _status(run, "j") == "running" and run.status == "running"


async def test_false_condition_skips_and_emits_skipped(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b", after="a.completed", condition="$.stages.a.result.amount > 5"),
        _agent("c", after="b.skipped"),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(
            db, flow_run_id=run.id, stage_id="a", outcome="completed", result={"amount": 1}
        )
        assert _status(run, "b") == "skipped"
        assert "b.skipped" in stages_by_outcome(run)
        assert fired == ["a", "c"] and _status(run, "c") == "running"
        assert stage_state(run, "a")["result"] == {"amount": 1}


async def test_skips_propagate_down_a_chain(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b", after="a.completed", condition="$.budget > 100"),
        _agent("c", after="b.completed"),
        _agent("d", after_all=["c.completed", "a.completed"]),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec, budget=1)
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="completed")
        assert [_status(run, s) for s in ("b", "c", "d")] == ["skipped"] * 3
        assert fired == ["a"]
        assert run.status == "completed" and run.current_stages == []


async def test_example_flow_low_amount_skips_finance_and_drafts(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("assess"),
        _approval(
            "finance",
            after="assess.completed",
            condition="$.stages.assess.result.amount > 5000",
        ),
        _agent("draft", after=["finance.approved", "finance.skipped"]),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(
            db, flow_run_id=run.id, stage_id="assess", outcome="completed", result={"amount": 1200}
        )
        assert _status(run, "finance") == "skipped"
        assert fired == ["assess", "draft"]
        await record_outcome(db, flow_run_id=run.id, stage_id="draft", outcome="completed")
        assert run.status == "completed"


async def test_example_flow_high_amount_asks_finance(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("assess"),
        _approval(
            "finance",
            after="assess.completed",
            condition="$.stages.assess.result.amount > 5000",
        ),
        _agent("draft", after=["finance.approved", "finance.skipped"]),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(
            db, flow_run_id=run.id, stage_id="assess", outcome="completed", result={"amount": 9000}
        )
        assert _status(run, "finance") == "waiting" and fired == ["assess", "finance"]
        await record_outcome(db, flow_run_id=run.id, stage_id="finance", outcome="approved")
        assert fired == ["assess", "finance", "draft"]


async def test_unhandled_rejection_ends_run_rejected_and_stops_open_stages(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(_approval("ok"), _agent("work"), _agent("after_work", after="work.completed"))
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(db, flow_run_id=run.id, stage_id="ok", outcome="rejected")
        # nothing listens to `ok.rejected`: the run ends at once, the other
        # branch is stopped rather than waited for
        assert run.status == "rejected" and run.current_stages == []
        assert _status(run, "work") == "skipped"
        assert stage_state(run, "work")["error"] == "flow rejected"
        en, de = flow_engine._finished_reason(run, parse_flow_spec(spec)) or ("", "")
        assert "'ok'" in en and "rejected" in en and "'ok'" in de
        # a late outcome after the run ended changes nothing and fires nothing
        await record_outcome(db, flow_run_id=run.id, stage_id="work", outcome="completed")
        assert _status(run, "work") == "skipped" and "after_work" not in fired


async def test_handled_rejection_continues(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(_approval("ok"), _agent("notify", after="ok.rejected"))
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(db, flow_run_id=run.id, stage_id="ok", outcome="rejected")
        assert run.status == "running" and fired == ["ok", "notify"]
        await record_outcome(db, flow_run_id=run.id, stage_id="notify", outcome="completed")
        assert run.status == "completed"


async def test_unhandled_failure_ends_run_failed_and_stops_open_stages(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(_agent("a"), _agent("b"), _agent("c", after="b.completed"))
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="failed", error="boom")
        assert run.status == "failed" and run.current_stages == []
        assert stage_state(run, "a")["error"] == "boom"
        assert _status(run, "b") == "skipped"
        assert stage_state(run, "b")["error"] == "flow failed"
        # a late outcome after the run ended changes nothing and fires nothing
        await record_outcome(db, flow_run_id=run.id, stage_id="b", outcome="completed")
        assert _status(run, "b") == "skipped" and "c" not in fired


async def test_handled_failure_continues(app_session: AppSessionFactory, fired: list[str]) -> None:
    spec = _spec(_agent("a"), _agent("fix", after="a.failed"))
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="failed")
        assert run.status == "running" and fired == ["a", "fix"]
        await record_outcome(db, flow_run_id=run.id, stage_id="fix", outcome="completed")
        assert run.status == "completed"


async def test_stage_kind_without_firer_fails(
    app_session: AppSessionFactory, fired: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(flow_engine.FIRERS, "approval")
    async with app_session(TENANT) as db:
        run = await _start(db, _spec(_approval("ok")))
        assert _status(run, "ok") == "failed"
        assert stage_state(run, "ok")["error"] == "stage kind not available"
        assert run.status == "failed"


async def test_handoff_stage_waits_and_completes(app_session: AppSessionFactory) -> None:
    name = f"ht.{uuid.uuid4().hex[:8]}"
    spec = _spec(
        {"id": "kickoff", "handoff": {"type": name, "to_department_id": DEPT}},
    )
    async with app_session(TENANT) as db:
        await create_handoff_type(
            db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
        )
        run = await _start(db, spec)
        handoff = (
            await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))
        ).scalar_one()
        state = stage_state(run, "kickoff")
        assert state["status"] == "waiting" and state["kind"] == "handoff"
        assert state["handoff_id"] == str(handoff.id)
        assert run.current_stages == ["kickoff"]
        handoff.status = "completed"
        await on_handoff_completed(db, handoff)
        assert _status(run, "kickoff") == "completed" and run.status == "completed"


async def test_rejected_handoff_no_longer_hangs(app_session: AppSessionFactory) -> None:
    first, second = f"ht.{uuid.uuid4().hex[:8]}", f"ht.{uuid.uuid4().hex[:8]}"
    async with app_session(TENANT) as db:
        for name in (first, second):
            await create_handoff_type(
                db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
            )
    spec = _spec(
        {"id": "kickoff", "handoff": {"type": first, "to_department_id": DEPT}},
        {
            "id": "build",
            "after": "kickoff.completed",
            "handoff": {"type": second, "to_department_id": DEPT},
        },
    )
    token = get_identity_provider().mint(tenant_id=TENANT, subject="u", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            pub = await client.post("/api/v1/flows", json={"spec": spec}, headers=headers)
            assert pub.status_code == 201
            started = await client.post(
                f"/api/v1/flow-versions/{pub.json()['id']}/start",
                json={"context": {}},
                headers=headers,
            )
            assert started.status_code == 201
            run_id = started.json()["id"]
            async with app_session(TENANT) as db:
                kickoff = (
                    await db.execute(
                        select(m.Handoff).where(m.Handoff.flow_run_id == uuid.UUID(run_id))
                    )
                ).scalar_one()
            r = await client.post(f"/api/v1/handoffs/{kickoff.id}/reject", headers=headers)
            assert r.status_code == 200

            run = await client.get(f"/api/v1/flow-runs/{run_id}", headers=headers)
            assert run.json()["status"] == "rejected"
            assert run.json()["currentStages"] == []
    async with app_session(TENANT) as db:
        stored = await db.get(m.FlowRun, uuid.UUID(run_id))
        assert stored is not None
        assert _status(stored, "kickoff") == "rejected"
        # the run ended at the unhandled rejection: `build` was never reached
        assert _status(stored, "build") is None


async def test_run_started_before_stage_states_still_advances(
    app_session: AppSessionFactory,
) -> None:
    first, second = f"ht.{uuid.uuid4().hex[:8]}", f"ht.{uuid.uuid4().hex[:8]}"
    spec = _spec(
        {"id": "kickoff", "handoff": {"type": first, "to_department_id": DEPT}},
        {
            "id": "build",
            "after": "kickoff.completed",
            "handoff": {"type": second, "to_department_id": DEPT},
        },
    )
    async with app_session(TENANT) as db:
        for name in (first, second):
            await create_handoff_type(
                db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
            )
        run = await _start(db, spec)
        handoff = (
            await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run.id))
        ).scalar_one()
        # what the old engine left behind: a handoff mapping, no stage states
        run.context = {k: v for k, v in run.context.items() if k != "stages"}
        await db.flush()
        handoff.status = "completed"
        await on_handoff_completed(db, handoff)
        assert _status(run, "kickoff") == "completed"
        assert _status(run, "build") == "waiting" and run.current_stages == ["build"]


async def test_firer_error_fails_stage_without_breaking_the_route(
    app_session: AppSessionFactory,
) -> None:
    first, second = f"ht.{uuid.uuid4().hex[:8]}", f"ht.{uuid.uuid4().hex[:8]}"
    async with app_session(TENANT) as db:
        for name in (first, second):
            await create_handoff_type(
                db, tenant_id=TENANT, name=name, payload_schema={"type": "object"}
            )
    spec = _spec(
        {"id": "kickoff", "handoff": {"type": first, "to_department_id": DEPT}},
        {
            "id": "build",
            "after": "kickoff.completed",
            "handoff": {"type": second, "to_department_id": DEPT},
        },
    )
    token = get_identity_provider().mint(tenant_id=TENANT, subject="u", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            pub = await client.post("/api/v1/flows", json={"spec": spec}, headers=headers)
            assert pub.status_code == 201
            started = await client.post(
                f"/api/v1/flow-versions/{pub.json()['id']}/start",
                json={"context": {}},
                headers=headers,
            )
            run_id = uuid.UUID(started.json()["id"])
            async with app_session(TENANT) as db:
                kickoff = (
                    await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run_id))
                ).scalar_one()
                # the next stage's handoff type disappears before it can fire
                ht = (
                    await db.execute(select(m.HandoffType).where(m.HandoffType.name == second))
                ).scalar_one()
                await db.delete(ht)
            await client.post(f"/api/v1/handoffs/{kickoff.id}/accept", json={}, headers=headers)
            r = await client.post(f"/api/v1/handoffs/{kickoff.id}/complete", headers=headers)
            assert r.status_code == 200
            assert r.json()["status"] == "completed"
    async with app_session(TENANT) as db:
        stored = await db.get(m.FlowRun, run_id)
        assert stored is not None
        assert _status(stored, "kickoff") == "completed"
        assert _status(stored, "build") == "failed"
        assert stage_state(stored, "build")["error"] == f"unknown handoff type: {second}"
        assert stored.status == "failed"


async def test_callers_cannot_record_skipped(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    async with app_session(TENANT) as db:
        run = await _start(db, _spec(_agent("a")))
        with pytest.raises(FlowError):
            await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="skipped")
        assert _status(run, "a") == "running"


@pytest.mark.parametrize(
    ("condition", "amount"),
    [
        ("$.stages.a.result.amount > 'high'", 5),  # 5 > "high"
        ("$.stages.a.result.amount > 3", {"nested": 1}),  # a dict against a number
    ],
)
async def test_condition_type_mismatch_fails_the_stage_and_ends_the_run(
    app_session: AppSessionFactory, fired: list[str], condition: str, amount: Any
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b", after="a.completed", condition=condition),
        _agent("c", after="b.completed"),
        _agent("side"),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(
            db, flow_run_id=run.id, stage_id="a", outcome="completed", result={"amount": amount}
        )
        assert _status(run, "b") == "failed"
        assert "condition" in stage_state(run, "b")["error"]
        # nothing listens to `b.failed`: the run ends instead of hanging, and
        # the branch still open is stopped
        assert run.status == "failed" and run.current_stages == []
        assert _status(run, "side") == "skipped"
        assert "b" not in fired and "c" not in fired


async def test_condition_error_follows_a_failed_listener(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    spec = _spec(
        _agent("a"),
        _agent("b", after="a.completed", condition="$.stages.a.result.amount > 'high'"),
        _agent("fix", after="b.failed"),
    )
    async with app_session(TENANT) as db:
        run = await _start(db, spec)
        await record_outcome(
            db, flow_run_id=run.id, stage_id="a", outcome="completed", result={"amount": 5}
        )
        assert _status(run, "b") == "failed"
        assert run.status == "running" and fired == ["a", "fix"]


async def test_unparseable_stored_condition_fails_the_stage(
    app_session: AppSessionFactory, fired: list[str]
) -> None:
    # stored before publish checked conditions
    spec = _spec(_agent("a"), _agent("b", after="a.completed", condition="$.budget ~ 1"))
    async with app_session(TENANT) as db:
        run = await _start(db, spec, budget=5)
        await record_outcome(db, flow_run_id=run.id, stage_id="a", outcome="completed")
        assert _status(run, "b") == "failed"
        assert "unsupported condition" in stage_state(run, "b")["error"]
        assert run.status == "failed"


async def test_downstream_handoff_with_invalid_payload_fails_its_stage(
    app_session: AppSessionFactory,
) -> None:
    first, second = f"ht.{uuid.uuid4().hex[:8]}", f"ht.{uuid.uuid4().hex[:8]}"
    async with app_session(TENANT) as db:
        await create_handoff_type(
            db, tenant_id=TENANT, name=first, payload_schema={"type": "object"}
        )
        await create_handoff_type(
            db,
            tenant_id=TENANT,
            name=second,
            payload_schema={
                "type": "object",
                "properties": {"customer": {"type": "string"}},
                "required": ["customer"],
            },
        )
    spec = _spec(
        {"id": "kickoff", "handoff": {"type": first, "to_department_id": DEPT}},
        {
            "id": "build",
            "after": "kickoff.completed",
            # nothing in the start data fills `customer`: it maps to null
            "handoff": {
                "type": second,
                "to_department_id": DEPT,
                "payload_map": {"customer": "$.customer"},
            },
        },
    )
    token = get_identity_provider().mint(tenant_id=TENANT, subject="u", role="org_admin")
    headers = {"Authorization": f"Bearer {token}"}
    app = create_app()
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            pub = await client.post("/api/v1/flows", json={"spec": spec}, headers=headers)
            assert pub.status_code == 201
            started = await client.post(
                f"/api/v1/flow-versions/{pub.json()['id']}/start",
                json={"context": {}},
                headers=headers,
            )
            assert started.status_code == 201
            run_id = uuid.UUID(started.json()["id"])
            async with app_session(TENANT) as db:
                kickoff = (
                    await db.execute(select(m.Handoff).where(m.Handoff.flow_run_id == run_id))
                ).scalar_one()
            await client.post(f"/api/v1/handoffs/{kickoff.id}/accept", json={}, headers=headers)
            r = await client.post(f"/api/v1/handoffs/{kickoff.id}/complete", headers=headers)
            assert r.status_code == 200
            assert r.json()["status"] == "completed"
    async with app_session(TENANT) as db:
        stored = await db.get(m.FlowRun, run_id)
        assert stored is not None
        assert _status(stored, "kickoff") == "completed"
        assert _status(stored, "build") == "failed"
        error = stage_state(stored, "build")["error"]
        assert second in error and "None is not of type 'string'" in error
        assert stored.status == "failed"
