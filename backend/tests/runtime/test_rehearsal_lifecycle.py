"""A rehearsal run (source "rehearsal") in the run lifecycle: it runs the
suite's frozen configuration as the member who started the suite, and leaves no
trace in history, statistics, notifications, the agent's status, the board or
the activity feed -- only its run row, token usage and audit entries."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.engine import RunResult, open_run_task
from oc8.agent.preamble import _origin_label
from oc8.agent.rehearsal import is_rehearsal
from oc8.agents.versioning import payload_hash, resolve_version, snapshot_agent
from oc8.auth import get_identity_provider
from oc8.chat.live import timeline_runs
from oc8.connections.acting import resolve_acting_person
from oc8.kpis.aggregate import compute_kpis
from oc8.main import create_app
from oc8.realtime.emit import note_focus, record_activity
from oc8.runtime.executor import execute_run
from oc8.runtime.intake import enqueue_run
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory
from tests.factories import _make_agent
from tests.runtime.test_turn_locks import _message

pytestmark = pytest.mark.asyncio


def _h(tenant: uuid.UUID) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject="op", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


async def _get(tenant: uuid.UUID, path: str) -> Any:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.get(f"/api/v1{path}", headers=_h(tenant))
            assert resp.status_code == 200, resp.text
            return resp.json()


async def _suite(
    db: AsyncSession,
    agent: m.Agent,
    payload: dict[str, Any],
    started_by: uuid.UUID | None = None,
) -> m.AgentTestSuiteRun:
    suite = m.AgentTestSuiteRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        payload=payload,
        payload_hash=payload_hash(payload),
        started_by=started_by,
    )
    db.add(suite)
    await db.flush()
    return suite


def _context(suite_id: uuid.UUID) -> dict[str, Any]:
    return {
        "rehearsal": {"suite_run_id": str(suite_id), "case_id": str(uuid.uuid4())},
        "task": "What is open?",
    }


async def _member(db: AsyncSession, tenant: uuid.UUID, subject: str = "anna") -> m.OrgMember:
    member = m.OrgMember(tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4())
    db.add(member)
    await db.flush()
    return member


class _Runtime:
    """Holds the run open until released; records what it saw while running."""

    def __init__(self, during: Any = None) -> None:
        self.thinking = asyncio.Event()
        self.release = asyncio.Event()
        self.during = during
        self.seen: dict[str, Any] = {}

    async def execute(self, db: AsyncSession, **kw: Any) -> RunResult:
        if self.during is not None:
            await self.during(db, kw, self.seen)
        self.thinking.set()
        await asyncio.wait_for(self.release.wait(), timeout=60)
        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="done",
            output="finished",
            tool_calls=[],
            steps=1,
        )


async def _queued_rehearsal(
    app_session: AppSessionFactory,
    *,
    foreign_suite: bool = False,
    frozen_runtime_ref: str | None = None,
) -> tuple[m.Agent, uuid.UUID, m.OrgMember]:
    """A queued rehearsal run whose suite a member started -- for the run's own
    agent, or (`foreign_suite`) for another agent of the same organisation.
    `frozen_runtime_ref` sets the runtime the suite's frozen payload pins."""
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        member = await _member(db, agent.tenant_id)
        owner = row
        if foreign_suite:
            owner = m.Agent(tenant_id=row.tenant_id, department_id=row.department_id, name="Ida")
            db.add(owner)
            await db.flush()
        frozen = await snapshot_agent(db, row)
        if frozen_runtime_ref is not None:
            frozen["runtime_ref"] = frozen_runtime_ref
        suite = await _suite(db, owner, frozen, started_by=member.id)
        run = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            source="rehearsal",
            state=RunState.QUEUED.value,
            context=_context(suite.id),
        )
        db.add(run)
        await db.flush()
    return agent, run.id, member


# -- the brief's four -----------------------------------------------------------


async def test_a_rehearsal_runs_the_frozen_snapshot(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session, mission="PUBLISHED")
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        row.mission = "FROZEN"
        await db.flush()
        suite = await _suite(db, row, await snapshot_agent(db, row))
        row.mission = "LIVE"
        await db.flush()
        run = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            agent_version_id=row.current_version_id,
            source="rehearsal",
            context=_context(suite.id),
        )
        db.add(run)
        await db.flush()
        assert (await resolve_version(db, run, row))["mission"] == "FROZEN"
        # Every other run still runs its pinned version.
        run.source, run.context = "manual", {"task": "x"}
        assert (await resolve_version(db, run, row))["mission"] == "PUBLISHED"


async def test_rehearsal_runs_are_not_listed_or_counted(app_session: AppSessionFactory) -> None:
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant, subject="op")
        suite = await _suite(db, agent, {})
        db.add_all(
            [
                m.AgentRun(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    source="manual",
                    state="done",
                    context={"task": "real"},
                ),
                m.AgentRun(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    source="rehearsal",
                    state="done",
                    context={
                        **_context(suite.id),
                        "on_behalf_of": str(member.id),
                        "originating_operator": "op",
                        "rendered_components": [{"key": "c"}],
                    },
                ),
            ]
        )
        await db.flush()
        assert (await compute_kpis(db, tenant_id=tenant, agent_id=agent.id)).run_count == 1
        # Nor on the Live timeline of the member it ran as.
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        live = select(func.count()).select_from(
            timeline_runs(agent=row, member=member, all_runs=True, reaches_runs=True).subquery()
        )
        assert (await db.execute(live)).scalar_one() == 1

    history = await _get(tenant, f"/agents/{agent.id}/runs")
    assert history["totalCount"] == 1
    assert [r["agentId"] for r in await _get(tenant, "/runs")] == [str(agent.id)]
    assert await _get(tenant, "/reports") == []


async def test_a_failed_rehearsal_sends_no_notification(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[str] = []

    async def on_run_failed(_db: AsyncSession, run: m.AgentRun) -> None:
        told.append(run.source)

    monkeypatch.setattr("oc8.runtime.repository.on_run_failed", on_run_failed)
    published: list[dict[str, Any]] = []

    class _Bus:
        async def publish_event(self, _tenant: Any, kind: str, data: Any, **_k: Any) -> None:
            if kind == "run.status":
                published.append(data)

    monkeypatch.setattr("oc8.realtime.bus.get_event_bus", lambda: _Bus())
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        suite = await _suite(db, agent, {})
        runs = [
            m.AgentRun(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                source=source,
                state=RunState.RUNNING.value,
                context=_context(suite.id) if source == "rehearsal" else {"task": "x"},
            )
            for source in ("rehearsal", "manual")
        ]
        db.add_all(runs)
        await db.flush()
        repo = RunRepository(db)
        for run in runs:
            await repo.transition(run, RunState.FAILED)
    assert told == ["manual"]
    # The run's own status event still goes out: the Tests tab follows it.
    assert [e["source"] for e in published] == ["rehearsal", "manual"]


async def _status(app_session: AppSessionFactory, agent: m.Agent) -> str:
    async with app_session(agent.tenant_id) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        return row.status


async def test_a_rehearsal_does_not_make_the_agent_busy(app_session: AppSessionFactory) -> None:
    agent, run_id, _member_row = await _queued_rehearsal(app_session)
    tenant = agent.tenant_id
    before = await _get(tenant, f"/agents/{agent.id}")
    runtime = _Runtime()
    turn = asyncio.create_task(execute_run(_message(run_id, tenant), runtime=runtime))
    try:
        await asyncio.wait_for(runtime.thinking.wait(), timeout=10)
        assert await _status(app_session, agent) == "idle"
        during = await _get(tenant, f"/agents/{agent.id}")
        assert during["status"] == before["status"]
        assert during["currentRunId"] is None
    finally:
        runtime.release.set()
        await asyncio.wait_for(turn, timeout=30)
    assert await _status(app_session, agent) == "idle"
    after = await _get(tenant, f"/agents/{agent.id}")
    assert after["status"] == before["status"]
    assert after["currentRunId"] is None
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.DONE.value


# -- identity -----------------------------------------------------------------


async def test_a_rehearsal_acts_as_the_member_who_started_the_suite(
    app_session: AppSessionFactory,
) -> None:
    async def look(db: AsyncSession, kw: dict[str, Any], seen: dict[str, Any]) -> None:
        run = await db.get(m.AgentRun, uuid.UUID(str(kw["run_id"])))
        assert run is not None
        seen["acting"] = (await resolve_acting_person(db, run)).member_id
        seen["operator"] = (run.context or {}).get("originating_operator")

    agent, run_id, member = await _queued_rehearsal(app_session)
    runtime = _Runtime(during=look)
    runtime.release.set()
    await execute_run(_message(run_id, agent.tenant_id), runtime=runtime)
    assert runtime.seen == {"acting": member.id, "operator": member.subject}


# -- parked items -------------------------------------------------------------


async def test_a_rehearsal_tells_the_model_it_is_a_manual_run(
    app_session: AppSessionFactory,
) -> None:
    """(a) The origin line must not leak "rehearsal": the agent is tested as it
    will run, not told it is being tested."""
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        run = m.AgentRun(
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            source="rehearsal",
            context=_context(uuid.uuid4()),
        )
        assert await _origin_label(db, run=run) == "manual run"


async def test_a_rehearsals_task_runs_no_hook_and_stays_off_the_board(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(b) The run's task is its anchor (tool calls, links, checkpoints), so it
    is kept -- but no plugin filter shapes it and no board lists it."""
    filtered: list[str] = []

    async def dispatch_filter(_ctx: Any, name: str, value: Any, **_k: Any) -> Any:
        filtered.append(name)
        return value

    monkeypatch.setattr("oc8.agent.engine.dispatch_filter", dispatch_filter)
    agent = await _make_agent(app_session)
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        suite = await _suite(db, agent, {})
        quiet = await open_run_task(
            db, agent=row, task_text="rehearsed", tenant_id=tenant, rehearsal=True
        )
        assert filtered == []
        real = await open_run_task(db, agent=row, task_text="real", tenant_id=tenant)
        assert filtered == ["task.before_create"]
        db.add_all(
            [
                m.AgentRun(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    task_id=quiet.id,
                    source="rehearsal",
                    state="done",
                    context=_context(suite.id),
                ),
                m.AgentRun(
                    tenant_id=tenant,
                    agent_id=agent.id,
                    task_id=real.id,
                    source="manual",
                    state="done",
                    context={"task": "real"},
                ),
            ]
        )
        await db.flush()
    assert [t["title"] for t in await _get(tenant, "/tasks")] == ["real"]
    board = await _get(tenant, f"/departments/{agent.department_id}/board")
    assert [t["title"] for t in board["tasks"]] == ["real"]


async def _activity_count(app_session: AppSessionFactory, tenant: uuid.UUID) -> int:
    async with app_session(tenant) as db:
        return (await db.execute(select(func.count(m.ActivityEvent.id)))).scalar_one()


async def test_a_rehearsal_writes_nothing_to_the_activity_feed(
    app_session: AppSessionFactory,
) -> None:
    """(c) In-process: whatever writes to the feed during the run (a control
    tool's trail, the focus line, the run's own end) writes nothing."""

    async def log(db: AsyncSession, kw: dict[str, Any], _seen: dict[str, Any]) -> None:
        agent = kw["agent"]
        await record_activity(
            db, tenant_id=agent.tenant_id, agent_id=agent.id, status="info", message="Recalls: x"
        )
        await note_focus(
            db, tenant_id=agent.tenant_id, agent_id=agent.id, task_id=None, focus="Reads x"
        )

    agent, run_id, _member_row = await _queued_rehearsal(app_session)
    runtime = _Runtime(during=log)
    runtime.release.set()
    await execute_run(_message(run_id, agent.tenant_id), runtime=runtime)
    assert await _activity_count(app_session, agent.tenant_id) == 0


async def test_a_rehearsal_through_the_tool_gateway_writes_nothing_to_the_feed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(c) Isolated: a control tool called through the gateway (here
    `search_memory`, which leaves a "Recalls" line) writes no feed line for a
    rehearsal -- and still does for any other run."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)

    async def recalled(*_a: Any, **_k: Any) -> str:
        return "Acme is a customer since 2019."

    monkeypatch.setattr("oc8.agent.control_tools.retrieve_context", recalled)
    counts: list[int] = []
    for rehearsal in (True, False):
        tenant = uuid.uuid4()
        async with app_session(tenant) as db:
            agent_id, run_id, _t = await _seed(db, tenant)
            if rehearsal:
                run = await db.get(m.AgentRun, run_id)
                assert run is not None
                run.source = "rehearsal"
                run.context = {**run.context, **_context(uuid.uuid4())}
        code, body = await _rpc(
            _token(tenant, agent_id, run_id),
            "tools/call",
            {"name": "search_memory", "arguments": {"query": "Acme"}},
        )
        assert code == 200, body
        counts.append(await _activity_count(app_session, tenant))
    assert counts[0] == 0
    assert counts[1] > 0


# -- a forged `rehearsal` key (security review) --------------------------------


async def test_a_forged_rehearsal_key_on_a_manual_run_changes_nothing(
    app_session: AppSessionFactory,
) -> None:
    """A trigger's payload lands in the context; a `rehearsal` key there must
    not make a real run a rehearsal: it is seen, counted and shown running,
    and acts as nobody the context names."""
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        member = await _member(db, tenant)
        suite = await _suite(db, agent, {}, started_by=member.id)
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="manual",
            state=RunState.QUEUED.value,
            context={**_context(suite.id), "member_id": str(member.id)},
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        assert not is_rehearsal(run)

    async def look(db: AsyncSession, kw: dict[str, Any], seen: dict[str, Any]) -> None:
        row = await db.get(m.AgentRun, uuid.UUID(str(kw["run_id"])))
        assert row is not None
        seen["acting"] = (await resolve_acting_person(db, row)).member_id
        seen["operator"] = (row.context or {}).get("originating_operator")
        seen["status"] = await _status(app_session, agent)

    runtime = _Runtime(during=look)
    runtime.release.set()
    await execute_run(_message(run_id, tenant), runtime=runtime)
    assert runtime.seen == {"acting": None, "operator": None, "status": "running"}
    assert (await _get(tenant, f"/agents/{agent.id}/runs"))["totalCount"] == 1


async def test_intake_drops_a_rehearsal_key_from_any_other_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Queue:
        async def enqueue(self, **_k: Any) -> None:
            return None

    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: _Queue())
    agent = await _make_agent(app_session)
    async with app_session(agent.tenant_id) as db:
        run, _ = await enqueue_run(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            context={**_context(uuid.uuid4()), "task": "hook body"},
            source="webhook",
        )
    assert "rehearsal" not in run.context
    assert run.context["task"] == "hook body"


async def test_a_rehearsal_whose_suite_is_another_agents_fails(
    app_session: AppSessionFactory,
) -> None:
    agent, run_id, _member_row = await _queued_rehearsal(app_session, foreign_suite=True)
    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(run_id, agent.tenant_id), runtime=runtime)
    assert runtime.thinking.is_set() is False
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.FAILED.value
        assert run.context["error"] == "rehearsal suite not found"
        assert "on_behalf_of" not in run.context


async def test_a_rehearsal_whose_frozen_runtime_cannot_rehearse_fails_and_never_runs(
    app_session: AppSessionFactory,
) -> None:
    """Checked again at execution, against the runtime the suite froze: a
    runtime that cannot simulate side effects must never get the run, even
    when the suite started on one that could."""
    agent, run_id, _member_row = await _queued_rehearsal(
        app_session, frozen_runtime_ref=str(uuid.uuid4())
    )
    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(run_id, agent.tenant_id), runtime=runtime)
    assert runtime.thinking.is_set() is False
    assert await _status(app_session, agent) == "idle"
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.FAILED.value
        assert run.context["error"] == "runtime cannot rehearse"
        assert "on_behalf_of" not in run.context


async def test_a_rehearsal_source_run_without_a_suite_fails_and_never_runs(
    app_session: AppSessionFactory,
) -> None:
    """The source column alone hides a run from lists, KPIs and notifications;
    such a run naming no suite must not run for real, invisibly."""
    agent = await _make_agent(app_session, status="idle")
    tenant = agent.tenant_id
    async with app_session(tenant) as db:
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="rehearsal",
            state=RunState.QUEUED.value,
            context={"task": "x"},
        )
        db.add(run)
        await db.flush()
        run_id = run.id
    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(run_id, tenant), runtime=runtime)
    assert runtime.thinking.is_set() is False
    assert await _status(app_session, agent) == "idle"
    assert await _activity_count(app_session, tenant) == 0
    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.state == RunState.FAILED.value
        assert row.context["error"] == "rehearsal suite not found"


# -- grading and recovery (Task 6) ----------------------------------------------


async def test_a_finished_rehearsal_is_graded_after_its_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """The executor hands an ended rehearsal to the judge in the background,
    after its own transaction committed."""
    from oc8.agent_tests import suites
    from oc8.agent_tests.suites import start_suite
    from oc8.modelrouter.types import CompletionResult, Usage

    async def judged(*_a: Any, **_k: Any) -> CompletionResult:
        return CompletionResult(
            text='{"verdict": "pass", "reason": "ok"}',
            tool_calls=[],
            usage=Usage(),
            stop_reason="stop",
            provider="openai",
            model="gpt-mini",
        )

    monkeypatch.setattr("oc8.agent_tests.judge.complete_with_fallback", judged)
    agent = await _make_agent(app_session, status="idle")
    async with app_session(agent.tenant_id) as db:
        member = await _member(db, agent.tenant_id)
        db.add(
            m.AgentTestCase(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                title="t",
                input="What is open?",
                expectation="Says what is open.",
                input_by=uuid.uuid4(),
                expectation_by=uuid.uuid4(),
            )
        )
        await db.flush()
        row = await db.get(m.Agent, agent.id)
        assert row is not None
        suite = await start_suite(db, agent=row, member_id=member.id, trigger="manual")
    async with app_session(agent.tenant_id) as db:
        result = (
            await db.execute(
                select(m.AgentTestResult).where(m.AgentTestResult.suite_run_id == suite.id)
            )
        ).scalar_one()
    assert result.agent_run_id is not None
    runtime = _Runtime()
    runtime.release.set()
    await execute_run(_message(result.agent_run_id, agent.tenant_id), runtime=runtime)
    await asyncio.gather(*suites._grading)

    async with app_session(agent.tenant_id) as db:
        graded = await db.get(m.AgentTestResult, result.id)
        done = await db.get(m.AgentTestSuiteRun, suite.id)
    assert graded is not None and graded.verdict == "pass"
    assert done is not None and done.state == "done" and done.passed == 1


async def test_a_reclaimed_rehearsal_writes_nothing_to_the_feed(
    app_session: AppSessionFactory,
) -> None:
    """A rehearsal whose worker died mid-run is failed like any run, but leaves
    no "worker died" line in the feed and does not touch the agent's status."""
    import datetime as dt

    from sqlalchemy import update

    from oc8.runtime.executor import recover_reclaimed
    from oc8.runtime.reconcile import ABANDONED_AFTER
    from tests.runtime.test_recovery import _reclaimed

    agent, run_id, _member_row = await _queued_rehearsal(app_session)
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        await RunRepository(db).transition(run, RunState.RUNNING)
    async with app_session(agent.tenant_id) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .values(updated_at=dt.datetime.now(tz=dt.UTC) - ABANDONED_AFTER * 2)
        )

    await recover_reclaimed(_reclaimed(run_id, agent.tenant_id))

    async with app_session(agent.tenant_id) as db:
        failed = await db.get(m.AgentRun, run_id)
        assert failed is not None and failed.state == RunState.FAILED.value
    assert await _activity_count(app_session, agent.tenant_id) == 0
