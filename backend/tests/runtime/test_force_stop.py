"""Stopping a run for good: also mid-call, and while it waits for an answer.

A plain Stop is cooperative: the run ends at its next step boundary, so an
in-flight model or tool call (up to 180 s) runs to its end first. A forced
stop (`force: true`, the same permission as Stop) aborts that call: the
executor that owns the run -- whichever replica it is -- sees the force flag
on the run's cancellation row within about a second and cancels the call.
When nothing owns the run any more (its heartbeat went stale), the force
closes it at once, the way the abandoned-run reconciler does.

A run waiting for input is woken by any Stop: its questions are closed and it
is re-queued, so the worker's before-start check ends it and frees the agent.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy import text as sql_text

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.auth import get_identity_provider
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from oc8.runtime.cancellation import FORCE_STOP_OUTPUT
from oc8.runtime.executor import execute_run
from oc8.runtime.queue import RunMessage
from oc8.runtime.reconcile import close_force_stopped_runs
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory
from tests.factories import with_person_id

pytestmark = pytest.mark.asyncio

TENANT = uuid.UUID(str(ACME_TENANT_ID))


class _RecordingQueue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        self.enqueued.append(run_id)


def _h(tenant: uuid.UUID, subject: str, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


async def _chat_run(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    *,
    state: str,
    agent_status: str = "idle",
    operator: str = "alice",
) -> tuple[uuid.UUID, uuid.UUID]:
    """A chat run of `operator`'s, in `state`: (run, agent)."""
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A", status=agent_status)
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            source="chat",
            state=state,
            context=await with_person_id(
                db, tenant, {"originating_operator": operator, "task": "work"}, mint=True
            ),
        )
        db.add(run)
        await db.flush()
        return run.id, agent.id


class _BlockingRuntime:
    """A runtime whose call never returns on its own: a model call in flight."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.aborted = False
        self.release = asyncio.Event()

    async def execute(self, db: Any, **kw: Any) -> RunResult:
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.aborted = True
            raise
        stopped = await kw["cancel_check"]()
        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="interrupted" if stopped else "done",
            output="Run cancelled by operator." if stopped else "finished",
        )


def _message(run_id: uuid.UUID, tenant: uuid.UUID) -> RunMessage:
    return RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False)


async def _record_cancel(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, *, force: bool
) -> None:
    """What the API of ANOTHER replica writes: only the cancellation row."""
    async with app_session(tenant) as db:
        db.add(
            m.RunCancellation(
                tenant_id=tenant,
                run_id=run_id,
                requested_at=_now(),
                cancellation_kind="operator_interrupted",
                force=force,
            )
        )


async def _cancel_rows(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID
) -> list[m.RunCancellation]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.RunCancellation).where(m.RunCancellation.run_id == run_id)))
            .scalars()
            .all()
        )


# --- stop while waiting for input ------------------------------------------------


@pytest.mark.parametrize(("door", "expected_status"), [("/stop", 202), ("/cancel", 200)])
async def test_stop_ends_a_run_waiting_for_input_and_frees_the_agent(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    door: str,
    expected_status: int,
) -> None:
    queue = _RecordingQueue()
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    tenant = uuid.uuid4()
    run_id, agent_id = await _chat_run(
        app_session, tenant, state=RunState.WAITING_FOR_INPUT.value, agent_status="running"
    )
    async with app_session(tenant) as db:
        clar = m.Clarification(
            tenant_id=tenant, run_id=run_id, agent_id=agent_id, question="Which one?"
        )
        db.add(clar)
        await db.flush()
        clar_id = clar.id

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(f"/api/v1/runs/{run_id}{door}", headers=_h(tenant, "alice"))
            assert r.status_code == expected_status, r.text
            assert r.json()["state"] == RunState.QUEUED.value
            assert r.json()["stopping"] is True

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        clar_row = await db.get(m.Clarification, clar_id)
        assert run is not None and run.state == RunState.QUEUED.value
        assert clar_row is not None and clar_row.status == "answered"
    assert queue.enqueued == [run_id]

    class _MustNotRun:
        async def execute(self, db: Any, **kw: Any) -> Any:
            raise AssertionError("a stopped run must not execute")

    await execute_run(_message(run_id, tenant), runtime=_MustNotRun())

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert agent is not None and agent.status == "idle"


# --- force stop of an in-flight call ---------------------------------------------


async def test_force_stop_aborts_an_in_flight_call_within_seconds(
    app_session: AppSessionFactory,
) -> None:
    """The force flag lands from another session -- another replica's API --
    and the owning executor aborts the call in flight and ends the run."""
    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    runtime = _BlockingRuntime()
    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=runtime))
    try:
        await asyncio.wait_for(runtime.entered.wait(), timeout=10)
        started = asyncio.get_running_loop().time()
        await _record_cancel(app_session, TENANT, run_id, force=True)
        # One poll (2 s) and the unwind.
        await asyncio.wait_for(asyncio.shield(worker), timeout=4.5)
        assert asyncio.get_running_loop().time() - started < 4.5
    finally:
        runtime.release.set()
        if not worker.done():
            worker.cancel()
    assert runtime.aborted

    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert run.context["cancellation_kind"] == "operator_interrupted"
        assert run.context["output"] == FORCE_STOP_OUTPUT
        assert run.context["forced"] is True
        assert agent is not None and agent.status == "idle"


async def _audit_actions(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID
) -> list[str]:
    async with app_session(tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.resource["run_id"].astext == str(run_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        return [e.action for e in events]


async def test_force_stop_waits_for_the_statement_in_flight_and_keeps_the_legs_audit(
    app_session: AppSessionFactory,
) -> None:
    """A force arriving while the run's session executes a statement waits for
    it, and cancels in the next await that is no statement (here a model
    call). The transaction stays whole: the audit event the leg staged for
    its tool call commits with the run's end."""
    from oc8.audit.chain import append_event

    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    entered = asyncio.Event()
    statements_done = 0

    class _SlowTool:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            nonlocal statements_done
            await append_event(
                db,
                tenant_id=TENANT,
                actor_type="agent",
                actor_id=kw["agent"].id,
                category="tool",
                action="tool.call:crm_write",
                resource={"run_id": str(run_id)},
                decision="allow",
            )
            entered.set()
            while True:
                # A tool's slow statement, then the next model call.
                await db.execute(sql_text("SELECT pg_sleep(0.5)"))
                statements_done += 1
                await asyncio.sleep(0.05)

    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=_SlowTool()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await _record_cancel(app_session, TENANT, run_id, force=True)
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
    finally:
        if not worker.done():
            worker.cancel()

    assert statements_done >= 1
    actions = await _audit_actions(app_session, TENANT, run_id)
    assert "tool.call:crm_write" in actions
    assert "run.force_stop.leg_discarded" not in actions
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert run.context["output"] == FORCE_STOP_OUTPUT
        assert agent is not None and agent.status == "idle"


async def test_a_statement_that_outlasts_the_wait_is_cut_off_and_the_gap_audited(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statement that runs past the wait is cut off after all: the run's
    transaction breaks and is rolled back, the run still ends, interrupted,
    its agent free -- and the audit chain says the leg's records were lost."""
    monkeypatch.setattr("oc8.runtime.executor.FORCE_STATEMENT_WAIT_SECONDS", 0.5)
    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    entered = asyncio.Event()

    class _InTheDatabase:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            entered.set()
            await db.execute(sql_text("SELECT pg_sleep(30)"))
            raise AssertionError("the statement should have been cut off")

    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=_InTheDatabase()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await _record_cancel(app_session, TENANT, run_id, force=True)
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
    finally:
        if not worker.done():
            worker.cancel()

    assert "run.force_stop.leg_discarded" in await _audit_actions(app_session, TENANT, run_id)
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert run.context["output"] == FORCE_STOP_OUTPUT
        assert agent is not None and agent.status == "idle"


@pytest.mark.parametrize(("door", "expected_status"), [("/stop", 202), ("/cancel", 200)])
async def test_force_stop_through_the_api_reaches_the_owning_executor(
    app_session: AppSessionFactory, door: str, expected_status: int
) -> None:
    """The API answers at once with `stopping: true`; the owner -- reached only
    through the database, as a run on another replica is -- ends the run."""
    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    runtime = _BlockingRuntime()
    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=runtime))
    app = create_app()
    try:
        await asyncio.wait_for(runtime.entered.wait(), timeout=10)
        async with LifespanManager(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post(
                    f"/api/v1/runs/{run_id}{door}",
                    json={"force": True},
                    headers=_h(TENANT, "alice"),
                )
                assert r.status_code == expected_status, r.text
                assert r.json()["stopping"] is True
        await asyncio.wait_for(asyncio.shield(worker), timeout=4.5)
    finally:
        runtime.release.set()
        if not worker.done():
            worker.cancel()
    assert runtime.aborted
    rows = await _cancel_rows(app_session, TENANT, run_id)
    assert len(rows) == 1 and rows[0].force is True
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert agent is not None and agent.status == "idle"


async def test_a_force_after_a_plain_stop_upgrades_the_same_row(
    app_session: AppSessionFactory,
) -> None:
    """Stop first, `Stopp erzwingen` 15 s later: one row, now forced."""
    tenant = uuid.uuid4()
    run_id, _agent = await _chat_run(app_session, tenant, state=RunState.RUNNING.value)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            plain = await c.post(f"/api/v1/runs/{run_id}/stop", headers=_h(tenant, "alice"))
            assert plain.status_code == 202
            forced = await c.post(
                f"/api/v1/runs/{run_id}/stop", json={"force": True}, headers=_h(tenant, "alice")
            )
            assert forced.status_code == 202
            # A live owner (fresh heartbeat): it is the owner that ends it.
            answer = forced.json()
            assert (answer["state"], answer["stopping"]) == (RunState.RUNNING.value, True)
            assert answer["forceRequested"] is True and answer["stopRequestedAt"] is not None
    rows = await _cancel_rows(app_session, tenant, run_id)
    assert len(rows) == 1 and rows[0].force is True


# --- force stop with the owner gone ----------------------------------------------


@pytest.mark.parametrize(("door", "expected_status"), [("/stop", 202), ("/cancel", 200)])
async def test_force_stop_closes_a_run_whose_owner_is_gone(
    app_session: AppSessionFactory, door: str, expected_status: int
) -> None:
    tenant = uuid.uuid4()
    run_id, agent_id = await _chat_run(
        app_session, tenant, state=RunState.RUNNING.value, agent_status="running"
    )
    async with app_session(tenant) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .values(updated_at=_now() - dt.timedelta(minutes=5))
        )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/runs/{run_id}{door}", json={"force": True}, headers=_h(tenant, "alice")
            )
            assert r.status_code == expected_status, r.text
            assert r.json()["state"] == RunState.INTERRUPTED.value
            assert r.json()["stopping"] is False

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert run.context["cancellation_kind"] == "operator_interrupted"
        assert run.context["output"] == FORCE_STOP_OUTPUT
        assert agent is not None and agent.status == "idle"


async def test_the_sweep_closes_a_forced_run_once_its_owner_falls_silent(
    app_session: AppSessionFactory,
) -> None:
    """Forced while the owner still beat, then the owner died: the sweep
    closes it once the heartbeat is stale; a forced run still beating, or a
    plainly stopped one, is left to its owner."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        # A real organisation: the sweep finds tenants the way production does.
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
    stale_id, stale_agent = await _chat_run(
        app_session, tenant, state=RunState.RUNNING.value, agent_status="running"
    )
    fresh_id, _ = await _chat_run(app_session, tenant, state=RunState.RUNNING.value)
    plain_id, _ = await _chat_run(app_session, tenant, state=RunState.RUNNING.value)
    async with app_session(tenant) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id.in_([stale_id, plain_id]))
            .values(updated_at=_now() - dt.timedelta(minutes=5))
        )
    await _record_cancel(app_session, tenant, stale_id, force=True)
    await _record_cancel(app_session, tenant, fresh_id, force=True)
    await _record_cancel(app_session, tenant, plain_id, force=False)

    closed = await close_force_stopped_runs()

    assert stale_id in closed
    assert fresh_id not in closed and plain_id not in closed
    async with app_session(tenant) as db:
        stale = await db.get(m.AgentRun, stale_id)
        fresh = await db.get(m.AgentRun, fresh_id)
        plain = await db.get(m.AgentRun, plain_id)
        agent = await db.get(m.Agent, stale_agent)
        assert stale is not None and stale.state == RunState.INTERRUPTED.value
        assert fresh is not None and fresh.state == RunState.RUNNING.value
        assert plain is not None and plain.state == RunState.RUNNING.value
        assert agent is not None and agent.status == "idle"


# --- permission and the plain stop -------------------------------------------------


async def test_force_needs_the_same_permission_as_stop(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    run_id, _agent = await _chat_run(app_session, tenant, state=RunState.RUNNING.value)
    async with app_session(tenant) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .values(updated_at=_now() - dt.timedelta(minutes=5))
        )
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            for body in (None, {"force": True}):
                # Not alice's run to stop: bob is refused either way.
                r = await c.post(
                    f"/api/v1/runs/{run_id}/stop", json=body, headers=_h(tenant, "bob")
                )
                assert r.status_code == 404
                # A member may not cancel through the admin door either way.
                r = await c.post(
                    f"/api/v1/runs/{run_id}/cancel",
                    json=body,
                    headers=_h(tenant, "emp", "member"),
                )
                assert r.status_code in (403, 404)
    assert await _cancel_rows(app_session, tenant, run_id) == []
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.RUNNING.value


async def test_a_plain_stop_still_waits_for_the_call_in_flight(
    app_session: AppSessionFactory,
) -> None:
    """Without force nothing is aborted: the call ends, and the run stops at
    its step boundary, as before."""
    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    runtime = _BlockingRuntime()
    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=runtime))
    try:
        await asyncio.wait_for(runtime.entered.wait(), timeout=10)
        await _record_cancel(app_session, TENANT, run_id, force=False)
        await asyncio.sleep(2.0)
        assert not worker.done() and not runtime.aborted
        runtime.release.set()
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
    finally:
        runtime.release.set()
        if not worker.done():
            worker.cancel()
    assert not runtime.aborted
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert "forced" not in run.context
        assert run.context["output"] != FORCE_STOP_OUTPUT
        assert agent is not None and agent.status == "idle"


# --- a call that will not unwind, a worker shutting down, a commit mid-run ------


async def test_a_call_that_will_not_unwind_is_left_its_session_and_the_run_ends_anyway(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancelled call keeps going past the unwind cap: it is not cancelled
    again, its session is closed to it (it can no longer write for a stopped
    run), and the run is ended on a fresh session, the gap audited -- before
    the call finishes; the executor then waits for it."""
    monkeypatch.setattr("oc8.runtime.executor.FORCE_POLL_SECONDS", 0.2)
    monkeypatch.setattr("oc8.runtime.executor.FORCE_UNWIND_SECONDS", 0.3)
    run_id, agent_id = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    entered = asyncio.Event()
    seen: dict[str, Any] = {}

    class _SlowToUnwind:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # A teardown that takes its time -- and is not cut short.
                await asyncio.sleep(1.5)
                async with app_session(TENANT) as other:
                    closed = await other.get(m.AgentRun, run_id)
                    seen["state_while_unwinding"] = closed.state if closed else None
                # Every way back into the abandoned session is refused: a
                # first statement, a second one, a commit.
                for attempt in ("first", "second"):
                    try:
                        await db.execute(sql_text("SELECT 1"))
                        seen[f"{attempt}_statement_ran"] = True
                    except Exception:
                        seen[f"{attempt}_statement_ran"] = False
                try:
                    await db.commit()
                    seen["commit_ran"] = True
                except Exception:
                    seen["commit_ran"] = False
                seen["unwound"] = True
                raise
            raise AssertionError("unreachable")

    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=_SlowToUnwind()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await _record_cancel(app_session, TENANT, run_id, force=True)
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
    finally:
        if not worker.done():
            worker.cancel()

    assert seen == {
        "state_while_unwinding": RunState.INTERRUPTED.value,
        "first_statement_ran": False,
        "second_statement_ran": False,
        "commit_ran": False,
        "unwound": True,
    }
    assert "run.force_stop.call_did_not_unwind" in await _audit_actions(app_session, TENANT, run_id)
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        agent = await db.get(m.Agent, agent_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value
        assert run.context["output"] == FORCE_STOP_OUTPUT
        assert run.context["call_did_not_unwind"] is True
        assert agent is not None and agent.status == "idle"


async def test_an_executor_cancelled_mid_call_still_awaits_the_calls_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker shutting down cancels the executor: the call is cancelled
    with it, and its cleanup (a sandbox's teardown) finishes before the
    executor goes on to close the session."""
    from types import SimpleNamespace

    from oc8.runtime.executor import _until_forced

    monkeypatch.setattr("oc8.runtime.executor.FORCE_POLL_SECONDS", 3600)
    entered = asyncio.Event()
    cleaned_up = False

    async def _work() -> str:
        nonlocal cleaned_up
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.3)
            cleaned_up = True
        return "never"

    fake_db: Any = SimpleNamespace(sync_session=SimpleNamespace(info={}))
    executor = asyncio.create_task(
        _until_forced(_work(), db=fake_db, tenant_id=TENANT, run_id=uuid.uuid4())
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    executor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await executor
    assert cleaned_up


async def test_the_statement_count_is_the_sessions_own(app_session: AppSessionFactory) -> None:
    """Another session's slow statement never counts for the run's session,
    nor does a connection the run's session gave back with a commit."""
    from oc8.db.session import tenant_session
    from oc8.runtime.executor import _statements_in_flight

    async with tenant_session(TENANT) as run_db:
        await run_db.execute(sql_text("SELECT 1"))
        assert _statements_in_flight(run_db) == 0
        busy = asyncio.Event()

        async def _other() -> None:
            async with tenant_session(TENANT) as other:
                await other.execute(sql_text("SELECT 1"))
                busy.set()
                await other.execute(sql_text("SELECT pg_sleep(1)"))

        other_task = asyncio.create_task(_other())
        await asyncio.wait_for(busy.wait(), timeout=5)
        await asyncio.sleep(0.2)
        assert _statements_in_flight(run_db) == 0
        # A commit mid-run, as the isolated runtime's: no transaction, idle.
        await run_db.commit()
        assert _statements_in_flight(run_db) == 0
        await other_task


async def test_a_run_that_committed_mid_run_is_stopped_without_waiting_out_the_cap(
    app_session: AppSessionFactory,
) -> None:
    """The isolated runtime commits its session before its container runs;
    the force then finds the session idle at once -- no 5 s wait."""
    from oc8.runtime.executor import FORCE_STATEMENT_WAIT_SECONDS

    run_id, _agent = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    entered = asyncio.Event()

    class _CommitsMidRun:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            await db.commit()
            await db.execute(
                sql_text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(TENANT)}
            )
            entered.set()
            await asyncio.Event().wait()  # the container works
            raise AssertionError("unreachable")

    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=_CommitsMidRun()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        started = asyncio.get_running_loop().time()
        await _record_cancel(app_session, TENANT, run_id, force=True)
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
        assert asyncio.get_running_loop().time() - started < FORCE_STATEMENT_WAIT_SECONDS
    finally:
        if not worker.done():
            worker.cancel()
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value


async def test_a_call_that_never_ends_is_let_go_after_the_teardown_cap(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An abandoned call that never ends does not pin the worker: after the
    teardown cap the executor lets it go, held so it is not collected."""
    from oc8.runtime import executor as ex

    monkeypatch.setattr(ex, "FORCE_POLL_SECONDS", 0.2)
    monkeypatch.setattr(ex, "FORCE_UNWIND_SECONDS", 0.2)
    monkeypatch.setattr(ex, "FORCE_TEARDOWN_SECONDS", 0.3)
    run_id, _agent = await _chat_run(app_session, TENANT, state=RunState.QUEUED.value)
    entered = asyncio.Event()
    stuck = asyncio.Event()

    class _NeverEnds:
        async def execute(self, db: Any, **kw: Any) -> RunResult:
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stuck.set()
                await asyncio.Event().wait()  # a teardown that hangs
            raise AssertionError("unreachable")

    before = set(ex._DETACHED)
    worker = asyncio.create_task(execute_run(_message(run_id, TENANT), runtime=_NeverEnds()))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await _record_cancel(app_session, TENANT, run_id, force=True)
        await asyncio.wait_for(asyncio.shield(worker), timeout=10)
        assert stuck.is_set()
        let_go = ex._DETACHED - before
        assert len(let_go) == 1
    finally:
        if not worker.done():
            worker.cancel()
        for call in ex._DETACHED - before:
            call.cancel()
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.INTERRUPTED.value


async def test_a_shutdown_during_the_unwind_does_not_cancel_the_call_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The executor cancelled while the aborted call unwinds: the call is not
    cancelled a second time, and is waited for only up to the teardown cap."""
    from types import SimpleNamespace

    from oc8.runtime import executor as ex

    monkeypatch.setattr(ex, "FORCE_UNWIND_SECONDS", 5.0)
    monkeypatch.setattr(ex, "FORCE_TEARDOWN_SECONDS", 0.3)
    entered = asyncio.Event()
    unwinding = asyncio.Event()
    release = asyncio.Event()
    cancels = 0

    async def _forced(*_a: Any) -> None:
        await entered.wait()

    monkeypatch.setattr(ex, "_force_watch", _forced)

    async def _work() -> None:
        nonlocal cancels
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancels += 1
            unwinding.set()
            while not release.is_set():  # a teardown that takes long
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    cancels += 1

    fake_db: Any = SimpleNamespace(sync_session=SimpleNamespace(info={}))
    before = set(ex._DETACHED)
    executor = asyncio.create_task(
        ex._until_forced(_work(), db=fake_db, tenant_id=TENANT, run_id=uuid.uuid4())
    )
    try:
        await asyncio.wait_for(unwinding.wait(), timeout=5)
        executor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(executor, timeout=3)
        assert cancels == 1
        assert len(ex._DETACHED - before) == 1
    finally:
        release.set()
        left = ex._DETACHED - before
        if left:
            await asyncio.wait(left, timeout=5)


async def test_closing_a_forced_run_gives_up_on_a_row_still_held(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old transaction still holds the run's row: the close waits only
    `_CLOSE_LOCK_TIMEOUT`, then leaves the run to the force sweep."""
    from oc8.db.session import tenant_session
    from oc8.runtime import cancellation

    monkeypatch.setattr(cancellation, "_CLOSE_LOCK_TIMEOUT", "300ms")
    run_id, _agent = await _chat_run(app_session, TENANT, state=RunState.RUNNING.value)
    async with tenant_session(TENANT) as holder:
        await holder.execute(select(m.AgentRun).where(m.AgentRun.id == run_id).with_for_update())
        async with tenant_session(TENANT) as closer:
            assert await cancellation.close_forced_run(closer, run_id) is False
    async with app_session(TENANT) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.RUNNING.value


async def test_closing_a_forced_run_restores_the_lock_timeout_it_found(
    app_session: AppSessionFactory,
) -> None:
    """The close shortens lock_timeout for its wait only: the transaction
    goes on with the value it had, not with '0' (no timeout at all)."""
    from oc8.db.session import tenant_session
    from oc8.runtime import cancellation

    run_id, _agent = await _chat_run(app_session, TENANT, state=RunState.RUNNING.value)
    async with tenant_session(TENANT) as closer:
        await closer.execute(sql_text("SET LOCAL lock_timeout = '7s'"))
        assert await cancellation.close_forced_run(closer, run_id) is True
        after = (await closer.execute(sql_text("SHOW lock_timeout"))).scalar_one()
        assert after == "7s"


async def test_an_ownerless_forced_close_is_audited(app_session: AppSessionFactory) -> None:
    """Nobody's executor ended it, so the chain says the system did."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
    run_id, agent_id = await _chat_run(
        app_session, tenant, state=RunState.RUNNING.value, agent_status="running"
    )
    async with app_session(tenant) as db:
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .values(updated_at=_now() - dt.timedelta(minutes=5))
        )
    await _record_cancel(app_session, tenant, run_id, force=True)

    assert run_id in await close_force_stopped_runs()

    async with app_session(tenant) as db:
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.action == "run.force_stop.closed_ownerless"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [(e.actor_type, e.resource["run_id"], e.resource["agent_id"]) for e in events] == [
            ("system", str(run_id), str(agent_id))
        ]
