"""Tests for the enqueue_run() intake service (§14.1/§8.3).

Owns dedup (idempotency_key), coalescing (coalesce_key), and the
commit-before-enqueue ordering. Queue isolation mirrors
tests/triggers/test_scheduler.py: a per-test RunQueue stream key injected by
monkeypatching the module-level get_run_queue lookup.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker, asker_stamp
from oc8.runtime.intake import enqueue_run
from oc8.runtime.queue import RunMessage, RunQueue
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.tenants.activity import TenantInactive, set_tenant_activity_gate
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _isolated_queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> RunQueue:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)
    return queue


async def _drain(queue: RunQueue) -> list[RunMessage]:
    messages: list[RunMessage] = []
    while (msg := await queue.dequeue(timeout=1.0)) is not None:
        messages.append(msg)
    return messages


async def test_plain_enqueue_creates_and_publishes(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run, published = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={"task": "hello"},
                source="manual",
            )
        run_id = run.id
        assert published is True
        assert run.state == RunState.QUEUED.value

        messages = await _drain(queue)
        assert len(messages) == 1
        assert messages[0]["run_id"] == str(run_id)
        assert messages[0]["tenant_id"] == str(tenant)
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.source == "manual"


async def test_same_idempotency_key_returns_existing(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run1, pub1 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K1",
            )
        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K1",
            )
        assert pub1 is True
        assert pub2 is False
        assert run1.id == run2.id

        messages = await _drain(queue)
        assert len(messages) == 1
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.idempotency_key == "K1")))
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_idempotency_dedup_survives_terminal_state(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run1, _ = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K2",
            )
        run1_id = run1.id

        # Drive the run to a terminal state (queued -> running -> done).
        async with app_session(tenant) as db:
            repo = RunRepository(db)
            row = await repo.get(run1_id)
            assert row is not None
            await repo.transition(row, RunState.RUNNING)
            await repo.transition(row, RunState.DONE)

        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K2",
            )
        assert pub2 is False
        assert run2.id == run1_id
        assert run2.state == RunState.DONE.value
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.idempotency_key == "K2")))
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_idempotency_conflict_path_keeps_tenant_binding(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The savepoint test. A row with key K is pre-inserted AND committed, so
    enqueue_run's INSERT loses the unique-index race and raises IntegrityError.
    The follow-up SELECT must still return the existing row -- which only holds
    if the IntegrityError unwinds a SAVEPOINT (leaving the outer transaction and
    its transaction-local app.tenant_id binding alive) rather than a bare
    rollback() (which would end the transaction, unbind the tenant, and make the
    RLS-scoped SELECT return zero rows -> NoResultFound)."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            repo = RunRepository(db)
            pre = await repo.create(
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K3",
            )
        pre_id = pre.id

        async with app_session(tenant) as db:
            run, published = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                idempotency_key="K3",
            )
        assert published is False
        assert run.id == pre_id

        messages = await _drain(queue)
        assert len(messages) == 0
    finally:
        await queue.close()


async def test_coalesce_increments_instead_of_stacking(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run1, pub1 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                coalesce_key="C1",
            )
        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                coalesce_key="C1",
            )
        assert pub1 is True
        assert pub2 is False
        assert run1.id == run2.id
        assert run2.coalesced_count == 1

        messages = await _drain(queue)
        assert len(messages) == 1
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.coalesce_key == "C1")))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].coalesced_count == 1


async def test_an_event_fire_is_never_folded_onto_a_working_run(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default, and why it is the default. An event fires because something
    specific happened; a run already past the point where it would have noticed
    will never go back for it, so folding would drop the event silently. Only a
    SCHEDULE repeats the same instruction, and only it asks for fold_running."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run1, _ = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="event",
                coalesce_key="C4",
            )
        run1_id = run1.id
        async with app_session(tenant) as db:
            repo = RunRepository(db)
            row = await repo.get(run1_id)
            assert row is not None
            await repo.transition(row, RunState.RUNNING)

        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="event",
                coalesce_key="C4",
            )
        assert pub2 is True
        assert run2.id != run1_id
    finally:
        await queue.close()


async def test_idempotency_key_bypasses_coalescing(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (I1): an event fire carries BOTH coalesce_key and
    idempotency_key. Coalescing must NOT short-circuit ahead of the key and
    drop it -- otherwise a redelivery of the same delivery_id creates a second
    run because the key was never persisted. With a queued run R1 present under
    the same coalesce_key, a fire that also supplies an idempotency_key must
    skip coalescing, create a NEW run, persist the key, and let the key dedupe
    the redelivery."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        # R1: an earlier delivery still queued under this trigger's coalesce_key.
        async with app_session(tenant) as db:
            run1, pub1 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="event",
                coalesce_key="trigger:T",
            )
        run1_id = run1.id
        assert pub1 is True

        # D2: a distinct delivery for the same trigger, carrying an
        # idempotency_key. Must NOT coalesce onto R1 -- it must create a new run
        # that persists the key.
        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="event",
                coalesce_key="trigger:T",
                idempotency_key="k2",
            )
        run2_id = run2.id
        assert pub2 is True
        assert run2_id != run1_id
        assert run2.idempotency_key == "k2"

        # R1 was untouched -- coalescing never ran.
        async with app_session(tenant) as db:
            r1 = await db.get(m.AgentRun, run1_id)
            assert r1 is not None
            assert r1.coalesced_count == 0

        # Redelivery of D2 (GitHub retry): the persisted key now dedupes it.
        async with app_session(tenant) as db:
            run3, pub3 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="event",
                coalesce_key="trigger:T",
                idempotency_key="k2",
            )
        assert pub3 is False
        assert run3.id == run2_id

        messages = await _drain(queue)
        # R1 published + D2 published; the redelivery did not.
        assert len(messages) == 2
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.idempotency_key == "k2")))
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_coalesce_folds_onto_a_run_that_is_already_working(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run1, _ = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                coalesce_key="C2",
            )
        run1_id = run1.id

        async with app_session(tenant) as db:
            repo = RunRepository(db)
            row = await repo.get(run1_id)
            assert row is not None
            await repo.transition(row, RunState.RUNNING)

        async with app_session(tenant) as db:
            run2, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="manual",
                coalesce_key="C2",
                fold_running=True,
            )
        # A repeat fire while the first one is still WORKING is the same
        # instruction twice, not a second piece of work. Folding it only while
        # the earlier run had not started yet meant a second container for one
        # agent, both reaching for the same ticket -- observed live, two
        # containers named for the same agent.
        assert pub2 is False
        assert run2.id == run1_id
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.coalesce_key == "C2")))
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].coalesced_count == 1


async def test_coalesce_scoped_to_agent(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent_a = uuid.uuid4()
    agent_b = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            _, pub1 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent_a,
                context={},
                source="manual",
                coalesce_key="C3",
            )
        async with app_session(tenant) as db:
            _, pub2 = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent_b,
                context={},
                source="manual",
                coalesce_key="C3",
            )
        assert pub1 is True
        assert pub2 is True
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        rows = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.coalesce_key == "C3")))
            .scalars()
            .all()
        )
        assert len(rows) == 2


async def test_different_sources_persist(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            run, published = await enqueue_run(
                db,
                tenant_id=tenant,
                agent_id=agent,
                context={},
                source="cron",
            )
        run_id = run.id
        assert published is True
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        assert row.source == "cron"


async def test_enqueue_run_refuses_an_inactive_organisation(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()

    async def gate(tenant_id: uuid.UUID) -> bool:
        return tenant_id != tenant

    set_tenant_activity_gate(gate)
    try:
        with pytest.raises(TenantInactive) as raised:
            async with app_session(tenant) as db:
                await enqueue_run(
                    db,
                    tenant_id=tenant,
                    agent_id=agent,
                    context={"task": "hello"},
                    source="manual",
                )
        assert raised.value.tenant_id == tenant
        assert await _drain(queue) == []
    finally:
        await queue.close()

    async with app_session(tenant) as db:
        runs = (
            (await db.execute(select(m.AgentRun).where(m.AgentRun.agent_id == agent)))
            .scalars()
            .all()
        )
        assert runs == []


_CONVERSATION = "conversation:00000000-0000-0000-0000-000000000001:login:4915112345678"


async def _enqueue(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent: uuid.UUID, key: str
) -> tuple[m.AgentRun, bool]:
    async with app_session(tenant) as db:
        return await enqueue_run(
            db,
            tenant_id=tenant,
            agent_id=agent,
            context={"task": "answer the customer"},
            source="webhook",
            coalesce_key=key,
        )


async def _resume(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID) -> None:
    """Started, parked on an approval, queued again by the decision."""
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        repo = RunRepository(db)
        for state in (RunState.RUNNING, RunState.WAITING_FOR_APPROVAL, RunState.QUEUED):
            await repo.transition(run, state)


async def test_a_conversation_message_is_not_folded_into_a_resumed_run(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resumed run only finishes the call it was held on: the customer's
    new message gets a run of its own (held behind it, `runtime.busy`)."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        held, _ = await _enqueue(app_session, tenant, agent, _CONVERSATION)
        await _resume(app_session, tenant, held.id)
        new, published = await _enqueue(app_session, tenant, agent, _CONVERSATION)
        assert published is True
        assert new.id != held.id
        assert len(await _drain(queue)) == 2
    finally:
        await queue.close()
    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, held.id)
        assert row is not None
        assert row.coalesced_count == 0


async def test_a_conversation_message_folds_into_a_run_not_yet_started(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        first, _ = await _enqueue(app_session, tenant, agent, _CONVERSATION)
        again, published = await _enqueue(app_session, tenant, agent, _CONVERSATION)
        assert (published, again.id, again.coalesced_count) == (False, first.id, 1)
        assert len(await _drain(queue)) == 1
    finally:
        await queue.close()


async def test_another_key_still_folds_into_a_resumed_run(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a conversation's key asks whether the run has started."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        held, _ = await _enqueue(app_session, tenant, agent, "trigger:abc")
        await _resume(app_session, tenant, held.id)
        again, published = await _enqueue(app_session, tenant, agent, "trigger:abc")
        assert (published, again.id) == (False, held.id)
    finally:
        await queue.close()


async def test_a_conversation_message_skips_a_run_an_executor_has_claimed(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In process, the executor holds its run locked with an uncommitted
    RUNNING for the whole run: to anyone else it still reads queued and
    unstarted. The message must not fold into it (nobody would read it) nor
    wait on its lock: it gets a run of its own, at once."""
    import asyncio

    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    agent = uuid.uuid4()
    try:
        claimed, _ = await _enqueue(app_session, tenant, agent, _CONVERSATION)
        async with app_session(tenant) as executor_db:
            run = await executor_db.get(
                m.AgentRun, claimed.id, with_for_update=True, populate_existing=True
            )
            assert run is not None
            await RunRepository(executor_db).transition(run, RunState.RUNNING)
            await executor_db.flush()

            new, published = await asyncio.wait_for(
                _enqueue(app_session, tenant, agent, _CONVERSATION), timeout=10
            )
            assert published is True
            assert new.id != claimed.id
        assert len(await _drain(queue)) == 2
    finally:
        await queue.close()
    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, claimed.id)
        assert row is not None
        assert row.coalesced_count == 0


@pytest.mark.parametrize("source", ["manual", "webhook", "chat", "delegation", "decision", "flow"])
async def test_only_an_event_says_which_message_started_the_run(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Whoever else brings the key along has forged it, or copied it."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant = uuid.uuid4()
    context = {"task": "x", "event_origin": {"source": "chat", "messages": []}}
    try:
        for given, kept in ((source, False), ("event", True)):
            async with app_session(tenant) as db:
                run, _ = await enqueue_run(
                    db, tenant_id=tenant, agent_id=uuid.uuid4(), context=context, source=given
                )
            assert ("event_origin" in run.context) is kept
    finally:
        await queue.close()


@pytest.mark.parametrize("login", ["same", "other", "none"])
async def test_a_folded_message_counts_only_when_it_came_in_the_same_way(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch, login: str
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()

    def origin(login_id: str, message: str) -> dict[str, object]:
        messages = [{"id": [message]}]
        return {"source": "s", "type": "t", "login_id": login_id, "messages": messages}

    first = {} if login == "none" else {"event_origin": origin("same", "1")}
    try:
        for extra in (
            first,
            {"event_origin": origin("other" if login == "other" else "same", "2")},
        ):
            async with app_session(tenant) as db:
                run, _ = await enqueue_run(
                    db,
                    tenant_id=tenant,
                    agent_id=agent,
                    context={"task": "x", **extra},
                    source="event",
                    coalesce_key="conversation:t:l:k",
                )
    finally:
        await queue.close()
    async with app_session(tenant) as db:
        row = await db.get_one(m.AgentRun, run.id)
    assert row.coalesced_count == 1
    kept = row.context.get("event_origin", {}).get("messages", [])
    assert [message["id"] for message in kept] == {
        "same": [["1"], ["2"]],
        "other": [["1"]],
        "none": [],
    }[login]


async def _call(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent: uuid.UUID,
    payload: str,
    *,
    asker: Asker = AUTOMATIC,
) -> tuple[m.AgentRun, bool]:
    """A webhook call, as `triggers.scheduler.fire_trigger` hands it over."""
    async with app_session(tenant) as db:
        return await enqueue_run(
            db,
            tenant_id=tenant,
            agent_id=agent,
            context={"task": f"Work the ticket\n\n{payload}", **asker_stamp(asker)},
            source="webhook",
            coalesce_key="trigger:abc",
            fold_text=payload,
        )


async def _tasks(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[str]:
    async with app_session(tenant) as db:
        rows = await db.scalars(select(m.AgentRun).order_by(m.AgentRun.created_at))
        return [run.context["task"] for run in rows]


async def test_a_folded_fire_brings_its_text(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    try:
        first, _ = await _call(app_session, tenant, agent, "ticket 1")
        async with app_session(tenant) as db:
            row = await db.get(m.AgentRun, first.id)
            assert row is not None
            stamped = row.updated_at
        second, published = await _call(app_session, tenant, agent, "ticket 2")
        assert (published, second.id, second.coalesced_count) == (False, first.id, 1)
        assert second.context["task"] == "Work the ticket\n\nticket 1\n\nticket 2"
        assert len(await _drain(queue)) == 1
    finally:
        await queue.close()
    assert await _tasks(app_session, tenant) == ["Work the ticket\n\nticket 1\n\nticket 2"]
    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, first.id)
        assert row is not None
        # The clock a stranded run is found by (`recover_stranded_runs`).
        assert row.updated_at == stamped


@pytest.mark.parametrize("asker", [OUTSIDE, UNIDENTIFIED], ids=["outside", "nobody_known"])
async def test_two_calls_nobody_can_name_the_sender_of_never_share_a_run(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    asker: Asker,
) -> None:
    """The run that answers Bob would have Ann's words in its task."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    try:
        for words in ("Ann: my number is 7", "Bob: hello"):
            _, published = await _call(app_session, tenant, agent, words, asker=asker)
            assert published is True
        assert len(await _drain(queue)) == 2
    finally:
        await queue.close()
    assert await _tasks(app_session, tenant) == [
        "Work the ticket\n\nAnn: my number is 7",
        "Work the ticket\n\nBob: hello",
    ]


@pytest.mark.parametrize("why", ["resumed", "another_asker", "too_long"])
async def test_a_fire_that_cannot_fold_gets_a_run_of_its_own(
    app_session: AppSessionFactory,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
) -> None:
    """Into a run queued again after an approval nobody would read it; one of
    an organisation's own system must not end up in a stranger's run; and a task
    does not grow without end."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    room = SPILL_THRESHOLD_CHARS - len("Work the ticket\n\nticket 1\n\n")
    late = "x" * (room + 1) if why == "too_long" else "ticket 2"
    try:
        first, _ = await _call(
            app_session,
            tenant,
            agent,
            "ticket 1",
            asker=OUTSIDE if why == "another_asker" else AUTOMATIC,
        )
        if why == "resumed":
            await _resume(app_session, tenant, first.id)
        second, published = await _call(app_session, tenant, agent, late)
        assert published is True and second.id != first.id
        assert len(await _drain(queue)) == 2
    finally:
        await queue.close()
    assert await _tasks(app_session, tenant) == [
        "Work the ticket\n\nticket 1",
        f"Work the ticket\n\n{late}",
    ]


async def test_calls_fold_until_the_task_is_as_long_as_one_result_may_be(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that fails on a small model's context takes every call with it."""
    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    calls = [f"{i:02d}" + "x" * 1498 for i in range(12)]
    try:
        for payload in calls:
            await _call(app_session, tenant, agent, payload)
    finally:
        await queue.close()
    tasks = await _tasks(app_session, tenant)
    assert [sum(payload in task for task in tasks) for payload in calls] == [1] * 12
    assert [len(task) for task in tasks] == [7525, 7525, 3019]
    assert max(map(len, tasks)) <= SPILL_THRESHOLD_CHARS


async def test_a_fire_skips_a_run_an_executor_has_claimed(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    queue = _isolated_queue(redis_url, monkeypatch)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    try:
        claimed, _ = await _call(app_session, tenant, agent, "ticket 1")
        async with app_session(tenant) as executor_db:
            run = await executor_db.get(
                m.AgentRun, claimed.id, with_for_update=True, populate_existing=True
            )
            assert run is not None
            await RunRepository(executor_db).transition(run, RunState.RUNNING)
            await executor_db.flush()
            new, published = await asyncio.wait_for(
                _call(app_session, tenant, agent, "ticket 2"), timeout=10
            )
            assert published is True and new.id != claimed.id
    finally:
        await queue.close()
