"""A run committed as queued whose stream entry never landed must still run.

Every run source commits the row first and publishes it second (the worker can
load the run the instant the entry exists, so it must be durable first). The
gap between the two is real: the process dies, Redis is down, the publish
raises. The row then sits in `queued` for ever -- the queue's reclaim only sees
entries that exist, and the abandoned-run sweep only looks at `running` -- and
the UI shows the work as waiting to start, indefinitely.

`recover_stranded_runs` re-publishes such runs. The dangerous half is not the
stranded run, it is the storm: republishing work that is legitimately waiting,
or republishing the same run on every tick. Most tests here are about what must
be LEFT ALONE.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent.engine import RunResult
from oc8.runtime.executor import execute_run
from oc8.runtime.intake import enqueue_run
from oc8.runtime.queue import RunMessage, RunQueue
from oc8.runtime.reconcile import recover_stranded_runs
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory

# The sweep is global by design -- it discovers every tenant, exactly as the
# abandoned-run sweep does -- so every assertion is about this test's own run.

pytestmark = pytest.mark.asyncio

STRANDED_FOR = dt.timedelta(minutes=30)


def _isolated_queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> RunQueue:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.reconcile.get_run_queue", lambda: queue)
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    return queue


async def _drain(queue: RunQueue) -> list[RunMessage]:
    messages: list[RunMessage] = []
    while (msg := await queue.dequeue(timeout=0.5)) is not None:
        messages.append(msg)
    return messages


def _mine(messages: list[RunMessage], run_id: uuid.UUID) -> list[RunMessage]:
    return [msg for msg in messages if msg["run_id"] == str(run_id)]


async def _agent(db: Any, tenant: uuid.UUID, *, status: str = "idle") -> m.Agent:
    if await db.get(m.Organization, tenant) is None:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
        await db.flush()
    dept = m.Department(tenant_id=tenant, name="Kundenservice", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Sina",
        status=status,
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    return agent


async def _run(
    db: Any,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    state: str = "queued",
    age: dt.timedelta = STRANDED_FOR,
    coalesce_key: str | None = None,
) -> uuid.UUID:
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent_id,
        state=state,
        context={"task": "x"},
        coalesce_key=coalesce_key,
    )
    db.add(run)
    await db.flush()
    # Explicit value, or the column's onupdate would stamp now() over it.
    await db.execute(
        update(m.AgentRun)
        .where(m.AgentRun.id == run.id)
        .values(updated_at=dt.datetime.now(tz=dt.UTC) - age)
    )
    await db.commit()
    return run.id


class _CountingRuntime:
    """Counts how often the runtime is actually entered -- the one number that
    says whether a run executed once."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, db: Any, **kw: Any) -> RunResult:
        self.calls += 1
        # Long enough for a second, concurrent delivery to get all the way to
        # the point where it would start the run too.
        await asyncio.sleep(0.3)
        return RunResult(
            task_id=uuid.uuid4(),
            agent_id=kw["agent"].id,
            status="done",
            output="finished",
            tool_calls=[],
            steps=1,
        )


async def test_a_stranded_queued_run_is_republished_and_executes_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)

    assert run_id in await recover_stranded_runs()

    mine = _mine(await _drain(queue), run_id)
    assert len(mine) == 1
    runtime = _CountingRuntime()
    for msg in mine:
        await execute_run(msg, runtime=runtime)
    assert runtime.calls == 1

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.DONE.value


async def test_a_young_queued_run_is_left_to_its_own_publish(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the threshold a run is simply waiting for a worker."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id, age=dt.timedelta(seconds=5))

    assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []


async def test_a_running_run_is_not_touched(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, status="running")
        run_id = await _run(db, tenant, agent.id, state="running")

    assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.RUNNING.value


async def test_a_published_run_still_waiting_in_the_stream_is_not_republished(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old is not stranded when the entry is right there: under load a run can
    wait in the stream longer than the threshold, and republishing every run of
    a backlog would double the backlog."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)
    await queue.enqueue(run_id=run_id, tenant_id=tenant)

    assert run_id not in await recover_stranded_runs()
    assert len(_mine(await _drain(queue), run_id)) == 1


async def test_a_double_publish_executes_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep cannot know an entry is not in flight somewhere; it relies on
    the worker refusing a run somebody else already started. Two deliveries of
    one run, processed at the same moment by two workers."""
    _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id, age=dt.timedelta(0))

    runtime = _CountingRuntime()
    first = RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="1-0", redelivered=False)
    second = RunMessage(
        run_id=str(run_id), tenant_id=str(tenant), entry_id="2-0", redelivered=False
    )
    await asyncio.gather(execute_run(first, runtime=runtime), execute_run(second, runtime=runtime))
    assert runtime.calls == 1

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.DONE.value
        hops = (
            (
                await db.execute(
                    select(m.RunStateTransition.to_state).where(
                        m.RunStateTransition.run_id == run_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert list(hops).count(RunState.RUNNING.value) == 1


async def test_concurrent_sweeps_republish_a_run_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)

    results = await asyncio.gather(*(recover_stranded_runs() for _ in range(4)))
    assert sum(run_id in r for r in results) == 1
    assert len(_mine(await _drain(queue), run_id)) == 1


async def test_a_run_another_sweep_holds_is_skipped_not_waited_for(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKIP LOCKED: a row somebody else is already republishing needs nothing
    from us, and waiting on it would stall the sweep behind them."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)

    async with app_session(tenant) as holder:
        await holder.execute(select(m.AgentRun.id).where(m.AgentRun.id == run_id).with_for_update())
        swept = await asyncio.wait_for(recover_stranded_runs(), timeout=20.0)
        assert run_id not in swept

    assert _mine(await _drain(queue), run_id) == []
    assert run_id in await recover_stranded_runs()


async def test_a_republished_run_is_not_republished_on_the_next_tick(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The marker: one republish per threshold window, not one per tick."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)

    assert run_id in await recover_stranded_runs()
    # Delivered (so not in the stream's backlog any more) but never acted on --
    # the case where only the marker stands between the run and a storm.
    assert len(_mine(await _drain(queue), run_id)) == 1
    for _ in range(3):
        assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []


async def test_a_run_of_an_agent_awaiting_hire_is_not_republished(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one hold the worker enforces: it refuses an agent that has not been
    hired. The run is picked up once the hold ends, as an ordinary stranded
    run."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, status="pending_approval")
        agent_id = agent.id
        run_id = await _run(db, tenant, agent.id)

    for _ in range(3):
        assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []

    async with app_session(tenant) as db:
        await db.execute(update(m.Agent).where(m.Agent.id == agent_id).values(status="idle"))
    assert run_id in await recover_stranded_runs()


@pytest.mark.parametrize("status", ["paused", "stopped"])
async def test_a_run_of_a_paused_or_stopped_agent_is_recovered(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """The worker runs these agents' queued runs (`stopped` is even the default
    status of a new agent), so a lost publish for one is a stranded run like
    any other."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, status=status)
        run_id = await _run(db, tenant, agent.id)

    assert run_id in await recover_stranded_runs()
    assert len(_mine(await _drain(queue), run_id)) == 1


async def test_a_stranded_run_that_keeps_being_coalesced_onto_is_still_recovered(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cron firing every minute folds each fire onto its still-queued run.
    If folding moved the marker, the run would look fresh for ever and the
    very trigger that wants it to run would be what keeps it stranded."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        agent_id = agent.id
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            state="queued",
            context={"task": "x"},
            coalesce_key="cron:poll",
        )
        db.add(run)
        await db.flush()
        run_id = run.id
        await db.execute(
            update(m.AgentRun)
            .where(m.AgentRun.id == run_id)
            .values(updated_at=dt.datetime.now(tz=dt.UTC) - STRANDED_FOR)
        )

    for _ in range(2):
        async with app_session(tenant) as db:
            folded, published = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent_id,
                context={"task": "x"},
                source="cron",
                coalesce_key="cron:poll",
            )
        assert folded.id == run_id
        assert published is False
    assert folded.coalesced_count == 2

    assert run_id in await recover_stranded_runs()
    assert len(_mine(await _drain(queue), run_id)) == 1


async def test_a_malformed_stream_entry_does_not_stop_the_sweep(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        run_id = await _run(db, tenant, agent.id)
    await queue.enqueue(run_id=uuid.uuid4(), tenant_id=tenant)
    await queue._client.xadd(queue._key, {"run_id": "not-a-uuid", "tenant_id": "x"})
    await queue._client.xadd(queue._key, {"garbage": "1"})

    assert run_id in await recover_stranded_runs()


async def test_a_duplicate_delivery_of_a_refused_run_records_its_ending_once(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The early exits (here the hire gate) used to run before the duplicate
    check, so two deliveries both wrote an activity event and both counted an
    outcome for the one run."""
    _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, status="pending_approval")
        agent_id = agent.id
        run_id = await _run(db, tenant, agent.id, age=dt.timedelta(0))

    runtime = _CountingRuntime()
    messages = [
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id=f"{i}-0", redelivered=False)
        for i in (1, 2)
    ]
    await asyncio.gather(*(execute_run(msg, runtime=runtime) for msg in messages))

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.state == RunState.FAILED.value
        events = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.agent_id == agent_id)))
            .scalars()
            .all()
        )
        assert len(events) == 1


async def test_a_run_waiting_behind_its_agents_running_run_is_not_republished(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One run per agent: the worker defers this run and its entry comes back
    on its own. Republishing it would only add an entry that defers too -- and
    every deferred entry keeps itself pending, so they would accumulate for as
    long as the agent is busy."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant, status="running")
        await _run(db, tenant, agent.id, state="running", age=dt.timedelta(0))
    # `_run` commits, and the tenant binding ends with the transaction.
    async with app_session(tenant) as db:
        run_id = await _run(db, tenant, agent.id)

    for _ in range(3):
        assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []


_CONVERSATION = "conversation:00000000-0000-0000-0000-000000000001:login:4915112345678"


@pytest.mark.parametrize("earlier", ["waiting_for_approval", "waiting_for_input"])
async def test_a_conversation_run_held_behind_an_earlier_one_is_not_republished(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    earlier: str,
) -> None:
    """The executor holds a conversation's run behind the earlier one whose
    reply waits (`runtime.busy`): republished, it would only defer again, and
    pending entries would pile up for as long as the approval is open."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _run(db, tenant, agent.id, state=earlier, coalesce_key=_CONVERSATION)
    async with app_session(tenant) as db:
        run_id = await _run(db, tenant, agent.id, coalesce_key=_CONVERSATION)

    for _ in range(3):
        assert run_id not in await recover_stranded_runs()
    assert _mine(await _drain(queue), run_id) == []


async def test_only_the_first_of_a_conversations_stranded_runs_is_republished(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both stranded in `queued` (the earlier one again after its approval):
    the earlier one goes first, the later waits behind it."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        first = await _run(db, tenant, agent.id, coalesce_key=_CONVERSATION)
    async with app_session(tenant) as db:
        second = await _run(db, tenant, agent.id, coalesce_key=_CONVERSATION)

    recovered = await recover_stranded_runs()
    assert first in recovered and second not in recovered
    drained = await _drain(queue)
    assert len(_mine(drained, first)) == 1
    assert _mine(drained, second) == []


async def test_another_conversations_stranded_run_is_republished(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = await _agent(db, tenant)
        await _run(db, tenant, agent.id, state="waiting_for_approval", coalesce_key=_CONVERSATION)
    async with app_session(tenant) as db:
        other = _CONVERSATION.replace("4915112345678", "4917000000000")
        run_id = await _run(db, tenant, agent.id, coalesce_key=other)

    assert run_id in await recover_stranded_runs()
    assert len(_mine(await _drain(queue), run_id)) == 1
