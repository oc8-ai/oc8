"""A trigger's precondition, checked in `sources._fire` for polled and pushed
events alike: `decide()` judges the event's summary, never its payload. Only
a confident "no" skips the event; uncertain, no answer, an error, a timeout
or no free decision slot all start the run. A skipped event counts as
handled: the cursor moves past it, the trigger shows "Condition not met",
and it is never asked about or fired again."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.decide import service as decide_service
from oc8.decide.types import Answer, Question
from oc8.events import sources, webhooks
from oc8.events.sources import CONDITION_NOT_MET, PolledEvent, poll_tick
from oc8.runtime.queue import RunQueue
from oc8.triggers.service import create_trigger
from tests.conftest import AppSessionFactory
from tests.events.polled import (
    CREDENTIAL_TYPE,
    EVENT_TYPE,
    FakePoller,
    Polled,
    baseline_then,
    event,
    polled_setup,
    register,
    use_kek,
)

pytestmark = pytest.mark.asyncio

CONDITION = "it is an invoice"


@pytest.fixture(autouse=True)
def _kek(monkeypatch: pytest.MonkeyPatch) -> None:
    use_kek(monkeypatch)


@pytest.fixture(autouse=True)
def _queue(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = RunQueue(redis_url, key=f"test:{uuid.uuid4()}")
    monkeypatch.setattr("oc8.runtime.intake.get_run_queue", lambda: queue)


@pytest.fixture(autouse=True)
def _own_sources() -> Iterator[None]:
    pollers = dict(sources._POLLERS)
    pushed = dict(webhooks._SOURCES)
    yield
    sources._POLLERS.clear()
    sources._POLLERS.update(pollers)
    webhooks._SOURCES.clear()
    webhooks._SOURCES.update(pushed)


class FakeDecide:
    """Stands in for `decide()`: records each call, answers `answer` (or
    raises it, or sleeps `delay` first)."""

    def __init__(self, answer: Answer | BaseException | None, delay: float = 0.0) -> None:
        self.answer = answer
        self.delay = delay
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return dict.fromkeys(kwargs["questions"], self.answer)


def _no(confidence: float = 0.95) -> Answer:
    return Answer(value=False, confidence=confidence, probabilities=None, path="decision")


def _yes() -> Answer:
    return Answer(value=True, confidence=0.97, probabilities=None, path="decision")


def _use(monkeypatch: pytest.MonkeyPatch, fake: FakeDecide) -> FakeDecide:
    monkeypatch.setattr(decide_service, "decide", fake)
    return fake


async def _trigger(
    app_session: AppSessionFactory, polled: Polled, *, precondition: str | None = CONDITION
) -> uuid.UUID:
    async with app_session(polled.tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="event",
            task_text="Handle it",
            event_source=polled.source,
            event_type=polled.event_type,
            event_target_credential_id=polled.credential_id,
            precondition=precondition,
        )
        return trigger.id


async def _cursor(
    app_session: AppSessionFactory, tenant: uuid.UUID, trigger_id: uuid.UUID
) -> m.EventSourceCursor:
    async with app_session(tenant) as db:
        row = await db.scalar(
            select(m.EventSourceCursor).where(m.EventSourceCursor.trigger_id == trigger_id)
        )
        assert row is not None
        return row


async def _due(app_session: AppSessionFactory, tenant: uuid.UUID) -> None:
    async with app_session(tenant) as db:
        for row in (await db.execute(select(m.EventSourceCursor))).scalars():
            row.next_poll_at = None


async def _runs(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AgentRun]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentRun)
                    .where(m.AgentRun.tenant_id == tenant)
                    .order_by(m.AgentRun.created_at)
                )
            )
            .scalars()
            .all()
        )


async def _polled_once(
    app_session: AppSessionFactory,
    events: list[PolledEvent] | None = None,
    *,
    precondition: str | None = CONDITION,
) -> tuple[Polled, uuid.UUID]:
    """A trigger past its baseline, then one poll that hands it `events`."""
    polled = await polled_setup(app_session)
    found = events if events is not None else [event(1)]
    register(polled, FakePoller(baseline_then(lambda _c: list(found))))
    trigger_id = await _trigger(app_session, polled, precondition=precondition)
    await poll_tick()  # baseline
    await _due(app_session, polled.tenant)
    await poll_tick()
    return polled, trigger_id


async def test_yes_starts_the_run_and_decide_judges_the_summary(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_yes()))

    polled, trigger_id = await _polled_once(app_session)

    assert len(await _runs(app_session, polled.tenant)) == 1
    [call] = fake.calls
    assert call["purpose"] == "trigger.precondition"
    assert call["tenant_id"] == polled.tenant
    assert call["context"] == "item 1"
    assert set(call["questions"]) == {"holds"}
    question = call["questions"]["holds"]
    assert isinstance(question, Question) and question.kind == "yes_no"
    assert question.instructions == f"Answer yes only if this holds for the event: {CONDITION}"
    # The trigger's agent: the LLM fallback answers with its model.
    assert call["agent"].id == polled.agent_id
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped is None


async def test_confident_no_skips_and_records_last_skipped(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, FakeDecide(_no()))

    polled, trigger_id = await _polled_once(app_session)

    assert await _runs(app_session, polled.tenant) == []
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped == CONDITION_NOT_MET == "Condition not met"
    assert row.last_skipped_at is not None
    assert row.cursor == {"pos": 6}  # moved past the skipped event
    async with app_session(polled.tenant) as db:
        trigger = await db.get(m.Trigger, trigger_id)
        assert trigger is not None
        # Not the Copilot's pause and catch-up reason, and still on.
        assert trigger.last_skip_reason is None and trigger.enabled


async def test_a_low_confidence_no_starts_the_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, FakeDecide(_no(confidence=0.6)))

    polled, trigger_id = await _polled_once(app_session)

    assert len(await _runs(app_session, polled.tenant)) == 1
    assert (await _cursor(app_session, polled.tenant, trigger_id)).last_skipped is None


async def test_the_organisations_threshold_decides_what_is_confident(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, FakeDecide(_no(confidence=0.6)))
    polled = await polled_setup(app_session)
    async with app_session(polled.tenant) as db:
        org = await db.get(m.Organization, polled.tenant)
        assert org is not None
        org.settings = {
            **(org.settings or {}),
            "decision_thresholds": {"trigger.precondition": 0.55},
        }
    register(polled, FakePoller(baseline_then(lambda _c: [event(1)])))
    trigger_id = await _trigger(app_session, polled)
    await poll_tick()
    await _due(app_session, polled.tenant)
    await poll_tick()

    assert await _runs(app_session, polled.tenant) == []
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped == CONDITION_NOT_MET


@pytest.mark.parametrize(
    "answer",
    [None, RuntimeError("decide broke"), ValueError("bad question")],
    ids=["no-answer", "error", "value-error"],
)
async def test_uncertain_or_error_starts_run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    answer: Answer | BaseException | None,
) -> None:
    fake = _use(monkeypatch, FakeDecide(answer))

    polled, trigger_id = await _polled_once(app_session)

    assert len(fake.calls) == 1
    assert len(await _runs(app_session, polled.tenant)) == 1
    assert (await _cursor(app_session, polled.tenant, trigger_id)).last_skipped is None


async def test_precondition_starts_run_when_decide_times_out(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A decision provider that hangs past the total timeout.
    assert sources.PRECONDITION_TIMEOUT_S >= decide_service.TOTAL_TIMEOUT_S
    fake = _use(monkeypatch, FakeDecide(_no(), delay=decide_service.TOTAL_TIMEOUT_S + 10))
    monkeypatch.setattr(sources, "PRECONDITION_TIMEOUT_S", 0.1)

    loop = asyncio.get_running_loop()
    started = loop.time()
    polled, _trigger_id = await _polled_once(app_session)

    assert len(fake.calls) == 1
    assert len(await _runs(app_session, polled.tenant)) == 1
    assert loop.time() - started < 15


async def test_a_full_semaphore_starts_the_run_without_asking(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_no()))
    monkeypatch.setattr(sources, "_DECIDE_SLOT_WAIT_S", 0.05)
    slots = sources._decision_slots()
    held = 0
    while not slots.locked():
        await slots.acquire()
        held += 1
    try:
        polled, _trigger_id = await _polled_once(app_session)
    finally:
        for _ in range(held):
            slots.release()

    assert held == 4  # OC8_DECISION_MAX_CONCURRENCY's default
    assert fake.calls == []
    assert len(await _runs(app_session, polled.tenant)) == 1


async def test_empty_summary_is_not_screened(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_no()))

    polled, _trigger_id = await _polled_once(
        app_session, [PolledEvent(delivery_id="d-1", payload={"id": 1}, summary="  \n ")]
    )

    assert fake.calls == []
    assert len(await _runs(app_session, polled.tenant)) == 1


async def test_without_a_precondition_decide_is_never_asked(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_no()))

    polled, _trigger_id = await _polled_once(app_session, precondition=None)

    assert fake.calls == []
    assert len(await _runs(app_session, polled.tenant)) == 1


async def test_skipped_event_advances_cursor_and_is_not_reasked(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.triggers import scheduler

    fake = _use(monkeypatch, FakeDecide(_no()))
    polled = await polled_setup(app_session)
    # The source keeps handing back the same event, as after a lost cursor write.
    register(polled, FakePoller(baseline_then(lambda _c: [event(1)])))
    trigger_id = await _trigger(app_session, polled)
    await poll_tick()
    await _due(app_session, polled.tenant)
    await poll_tick()
    assert len(fake.calls) == 1
    first = await _cursor(app_session, polled.tenant, trigger_id)
    assert first.cursor == {"pos": 6}
    assert first.last_skipped == CONDITION_NOT_MET

    fired: list[Any] = []

    async def recorded(*args: Any, **kwargs: Any) -> bool:
        fired.append(kwargs)
        return True

    monkeypatch.setattr(scheduler, "fire_trigger", recorded)
    await _due(app_session, polled.tenant)
    await poll_tick()

    assert len(fake.calls) == 1  # not asked again
    assert fired == []
    again = await _cursor(app_session, polled.tenant, trigger_id)
    assert again.cursor == {"pos": 7}
    assert again.last_skipped_at == first.last_skipped_at  # not a new skip
    assert await _runs(app_session, polled.tenant) == []


async def test_a_skip_among_events_past_the_tick_cap_is_not_reasked(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the per-tick cap the cursor stays put and the same events come
    back: those already skipped are handled, not asked again."""
    monkeypatch.setattr(sources, "MAX_EVENTS_PER_TICK", 1)

    class EveryOther(FakeDecide):
        async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
            self.calls.append(kwargs)
            return {"holds": _no() if kwargs["context"] == "item 1" else _yes()}

    fake = _use(monkeypatch, EveryOther(None))
    polled = await polled_setup(app_session)
    register(polled, FakePoller(baseline_then(lambda _c: [event(1), event(2), event(3)])))
    trigger_id = await _trigger(app_session, polled)
    await poll_tick()
    for _ in range(3):
        await _due(app_session, polled.tenant)
        await poll_tick()

    assert [call["context"] for call in fake.calls] == ["item 1", "item 2", "item 3"]
    runs = await _runs(app_session, polled.tenant)
    assert len(runs) == 2
    assert (await _cursor(app_session, polled.tenant, trigger_id)).last_skipped == CONDITION_NOT_MET


# --- a poller that shares one poll among an agent's triggers -------------------------


async def test_a_shared_poll_records_the_skip_on_the_trigger_that_wanted_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_no()))
    polled = await polled_setup(
        app_session, config=[{"key": "channel", "label": "Channel", "default": ""}]
    )
    arrived: list[PolledEvent] = []

    async def poller(
        _login: dict[str, str], _config: dict[str, Any], cursor: dict[str, Any] | None
    ) -> sources.PollResult:
        return sources.PollResult(next_cursor={"n": 1}, events=list(arrived) if cursor else [])

    sources.register_poller(
        polled.source,
        EVENT_TYPE,
        poller,
        credential_type=CREDENTIAL_TYPE,
        merge=lambda configs: configs[0],
        match=lambda config, payload: payload["channel"] == config["channel"],
    )
    async with app_session(polled.tenant) as db:
        screened = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="event",
            task_text="Invoices",
            event_source=polled.source,
            event_type=EVENT_TYPE,
            event_target_credential_id=polled.credential_id,
            event_config={"channel": "a"},
            precondition=CONDITION,
        )
        plain = await create_trigger(
            db,
            tenant_id=polled.tenant,
            agent_id=polled.agent_id,
            kind="event",
            task_text="Everything in b",
            event_source=polled.source,
            event_type=EVENT_TYPE,
            event_target_credential_id=polled.credential_id,
            event_config={"channel": "b"},
        )
        screened_id, plain_id = screened.id, plain.id
    await poll_tick()
    arrived[:] = [
        PolledEvent("m-1", {"channel": "a"}, "a lunch menu"),
        PolledEvent("m-2", {"channel": "b"}, "a note"),
    ]
    await _due(app_session, polled.tenant)
    await poll_tick()

    assert [call["context"] for call in fake.calls] == ["a lunch menu"]
    runs = await _runs(app_session, polled.tenant)
    assert [run.context["trigger_id"] for run in runs] == [str(plain_id)]
    assert (
        await _cursor(app_session, polled.tenant, screened_id)
    ).last_skipped == CONDITION_NOT_MET
    assert (await _cursor(app_session, polled.tenant, plain_id)).last_skipped is None

    await _due(app_session, polled.tenant)
    await poll_tick()
    assert len(fake.calls) == 1  # the same events again: nothing asked or fired twice
    assert len(await _runs(app_session, polled.tenant)) == 1


# --- a pushed event ----------------------------------------------------------------


async def test_pushed_event_precondition_uses_summary(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings
    from tests.events.test_webhook_sources import EVENT_TYPE as PUSHED_EVENT
    from tests.events.test_webhook_sources import _body, _http, _post, _setup, _url

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
    fake = _use(monkeypatch, FakeDecide(_no()))
    pushed, _fake_source = await _setup(app_session)
    async with app_session(pushed.tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=pushed.tenant,
            agent_id=pushed.agent_id,
            kind="event",
            task_text="Handle it",
            event_source=pushed.source,
            event_type=PUSHED_EVENT,
            event_target_credential_id=pushed.credential_id,
            precondition=CONDITION,
        )
        trigger_id = trigger.id

    payload = {"id": "a-1", "text": "lunch is ready", "secret_field": "payload-only"}
    async with _http() as http:
        got = await _post(http, _url(pushed), _body(payload))
        again = await _post(http, _url(pushed), _body(payload))

    assert got.status_code == 200 and again.status_code == 200
    [call] = fake.calls
    assert call["context"] == "lunch is ready"
    assert "payload-only" not in json.dumps(
        {k: v for k, v in call.items() if k not in {"agent", "questions"}}, default=str
    )
    assert await _runs(app_session, pushed.tenant) == []
    row = await _cursor(app_session, pushed.tenant, trigger_id)
    assert row.last_skipped == CONDITION_NOT_MET and row.last_skipped_at is not None


async def test_precondition_holds_is_false_only_for_a_confident_no(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    polled = await polled_setup(app_session)
    register(polled, FakePoller(baseline_then(lambda _c: [])))
    trigger_id = await _trigger(app_session, polled)
    item = event(1)
    for answer, holds in [
        (_no(), False),
        (_no(confidence=0.79), True),
        (_yes(), True),
        (None, True),
        (RuntimeError("down"), True),
    ]:
        _use(monkeypatch, FakeDecide(answer))
        async with app_session(polled.tenant) as db:
            trigger = await db.get(m.Trigger, trigger_id)
            assert trigger is not None
            assert await sources.precondition_holds(db, trigger, item) is holds, answer
            assert await sources.precondition_holds(db, trigger, PolledEvent("d-2", {"id": 2}, ""))


# --- fix round: the agent's other triggers, the screening budget ----------------------


async def _pushed_setup(app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> Any:
    from oc8.config import get_settings
    from tests.events.test_webhook_sources import _setup

    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1/32")
    monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
    pushed, _fake_source = await _setup(app_session)
    return pushed


async def _pushed_trigger(
    app_session: AppSessionFactory, pushed: Any, *, task: str, precondition: str | None
) -> uuid.UUID:
    from tests.events.test_webhook_sources import EVENT_TYPE as PUSHED_EVENT

    async with app_session(pushed.tenant) as db:
        trigger = await create_trigger(
            db,
            tenant_id=pushed.tenant,
            agent_id=pushed.agent_id,
            kind="event",
            task_text=task,
            event_source=pushed.source,
            event_type=PUSHED_EVENT,
            event_target_credential_id=pushed.credential_id,
            precondition=precondition,
        )
        return trigger.id


async def test_a_pushed_skip_tries_the_agents_next_trigger(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.events.test_webhook_sources import _body, _http, _post, _url

    fake = _use(monkeypatch, FakeDecide(_no()))
    pushed = await _pushed_setup(app_session, monkeypatch)
    screened = await _pushed_trigger(app_session, pushed, task="Invoices", precondition=CONDITION)
    plain = await _pushed_trigger(app_session, pushed, task="Everything", precondition=None)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1", "text": "lunch is ready"}))

    assert got.status_code == 200
    assert len(fake.calls) == 1
    runs = await _runs(app_session, pushed.tenant)
    assert [run.context["trigger_id"] for run in runs] == [str(plain)]
    assert (await _cursor(app_session, pushed.tenant, screened)).last_skipped == CONDITION_NOT_MET
    assert (await _cursor(app_session, pushed.tenant, plain)).last_skipped is None


async def test_a_shared_poll_skip_tries_the_agents_next_trigger(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _use(monkeypatch, FakeDecide(_no()))
    polled = await polled_setup(
        app_session, config=[{"key": "channel", "label": "Channel", "default": ""}]
    )
    arrived: list[PolledEvent] = []

    async def poller(
        _login: dict[str, str], _config: dict[str, Any], cursor: dict[str, Any] | None
    ) -> sources.PollResult:
        return sources.PollResult(next_cursor={"n": 1}, events=list(arrived) if cursor else [])

    sources.register_poller(
        polled.source,
        EVENT_TYPE,
        poller,
        credential_type=CREDENTIAL_TYPE,
        merge=lambda configs: configs[0],
        match=lambda config, payload: payload["channel"] == config["channel"],
    )
    ids = []
    async with app_session(polled.tenant) as db:
        for task, condition in (("Invoices", CONDITION), ("Everything in a", None)):
            trigger = await create_trigger(
                db,
                tenant_id=polled.tenant,
                agent_id=polled.agent_id,
                kind="event",
                task_text=task,
                event_source=polled.source,
                event_type=EVENT_TYPE,
                event_target_credential_id=polled.credential_id,
                event_config={"channel": "a"},
                precondition=condition,
            )
            ids.append(trigger.id)
    screened, plain = ids
    await poll_tick()
    arrived[:] = [PolledEvent("m-1", {"channel": "a"}, "a lunch menu")]
    await _due(app_session, polled.tenant)
    await poll_tick()

    assert len(fake.calls) == 1
    runs = await _runs(app_session, polled.tenant)
    assert [run.context["trigger_id"] for run in runs] == [str(plain)]
    assert (await _cursor(app_session, polled.tenant, screened)).last_skipped == CONDITION_NOT_MET

    await _due(app_session, polled.tenant)
    await poll_tick()
    assert len(fake.calls) == 1 and len(await _runs(app_session, polled.tenant)) == 1


async def test_a_polls_events_are_judged_at_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three events, each judged for 0.4 s, in a 1 s budget: only judged
    together do all three come back in time (and all three are skipped)."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "decision_poll_budget_s", 1.0)
    fake = _use(monkeypatch, FakeDecide(_no(), delay=0.4))

    polled, trigger_id = await _polled_once(app_session, [event(1), event(2), event(3)])

    assert len(fake.calls) == 3
    assert await _runs(app_session, polled.tenant) == []
    assert (await _cursor(app_session, polled.tenant, trigger_id)).cursor == {"pos": 8}


async def test_a_slow_decide_across_a_poll_stays_within_the_budget_and_the_rest_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "decision_poll_budget_s", 0.5)
    fake = _use(monkeypatch, FakeDecide(_no(), delay=60))
    events = [event(n) for n in range(1, 7)]  # more than the 4 decision slots

    loop = asyncio.get_running_loop()
    started = loop.time()
    polled, trigger_id = await _polled_once(app_session, events)

    assert loop.time() - started < 15
    assert 1 <= len(fake.calls) <= 4
    assert len(await _runs(app_session, polled.tenant)) == 6  # unjudged: they run
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped is None and row.cursor == {"pos": 11}


async def test_a_slow_decide_on_push_answers_within_the_budget(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings
    from tests.events.test_webhook_sources import _body, _http, _post, _url

    monkeypatch.setattr(get_settings(), "decision_push_budget_s", 0.3)
    fake = _use(monkeypatch, FakeDecide(_no(), delay=60))
    pushed = await _pushed_setup(app_session, monkeypatch)
    await _pushed_trigger(app_session, pushed, task="Invoices", precondition=CONDITION)

    async with _http() as http:
        loop = asyncio.get_running_loop()
        started = loop.time()
        got = await _post(http, _url(pushed), _body({"id": "a-1", "text": "lunch is ready"}))
        took = loop.time() - started

    assert got.status_code == 200
    assert took < 5
    assert len(fake.calls) == 1
    assert len(await _runs(app_session, pushed.tenant)) == 1


async def test_a_cancelled_deliver_releases_its_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    claimed: list[str] = []
    released: list[str] = []

    async def claim(key: str) -> bool:
        claimed.append(key)
        return True

    async def release(key: str) -> None:
        released.append(key)

    async def events_of(*_args: Any, **_kwargs: Any) -> list[PolledEvent]:
        return [PolledEvent("a-1", {"id": "a-1"}, "hello")]

    async def dispatch(*_args: Any, **_kwargs: Any) -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(webhooks, "_claim", claim)
    monkeypatch.setattr(webhooks, "_release", release)
    monkeypatch.setattr(webhooks, "_events_of", events_of)
    monkeypatch.setattr(webhooks, "_dispatch", dispatch)

    class _Spec:
        source = "push"
        event_type = "message.pushed"

    verified = webhooks.Verified(
        spec=_Spec(),  # type: ignore[arg-type]
        source=None,  # type: ignore[arg-type]
        credential_id=uuid.uuid4(),
        fields={},
    )
    delivery = webhooks.Delivery(
        tenant_id=uuid.uuid4(), capa="push", body=b"[]", verified=(verified,)
    )
    with pytest.raises(asyncio.CancelledError):
        await webhooks.deliver(delivery)
    assert released == claimed and len(claimed) == 1

    # A release that fails never hides the cancel.
    async def broken_release(key: str) -> None:
        released.append(key)
        raise RuntimeError("redis gone")

    monkeypatch.setattr(webhooks, "_release", broken_release)
    with pytest.raises(asyncio.CancelledError):
        await webhooks.deliver(delivery)
    assert len(released) == 2


@pytest.mark.parametrize(("path", "skips"), [("decision", False), ("llm", True)])
async def test_a_decision_models_answer_on_a_cut_summary_does_not_skip(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, path: str, skips: bool
) -> None:
    """The decision model saw the summary cut to its cap: its "no" is not
    trusted. The LLM read the whole summary: its "no" is."""
    answer = Answer(value=False, confidence=0.99, probabilities=None, path=path)  # type: ignore[arg-type]
    _use(monkeypatch, FakeDecide(answer))

    async def cap(*_args: Any, **_kwargs: Any) -> int:
        return 4  # shorter than "item 1"

    monkeypatch.setattr(decide_service, "decision_context_cap", cap)

    polled, _trigger_id = await _polled_once(app_session)

    assert len(await _runs(app_session, polled.tenant)) == (0 if skips else 1)


async def test_the_outer_backstop_leaves_decide_its_own_deadline() -> None:
    assert sources.PRECONDITION_TIMEOUT_S == 28.0


async def test_a_polls_events_wait_for_a_decision_slot_within_the_budget(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six events, four slots, 0.3 s each: the last two wait for a slot past
    the single-event slot wait, but well within the budget -- judged, not
    started unscreened."""
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "decision_poll_budget_s", 5.0)
    monkeypatch.setattr(sources, "_DECIDE_SLOT_WAIT_S", 0.1)
    fake = _use(monkeypatch, FakeDecide(_no(), delay=0.3))

    polled, trigger_id = await _polled_once(app_session, [event(n) for n in range(1, 7)])

    assert len(fake.calls) == 6
    assert await _runs(app_session, polled.tenant) == []
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped == CONDITION_NOT_MET and row.cursor == {"pos": 11}
