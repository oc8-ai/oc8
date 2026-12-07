"""Trigger preconditions through the real `decide()`: only the decision
adapter and the LLM path are faked. Polled (`poll_tick`, `_fire_events`) and
pushed (`deliver`) events alike: the decision model's answer, the purpose's
threshold, the decision audit row and its subject, and locality -- the
summary of an event for an agent kept on a local model never reaches a cloud
decision model."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.decide import service as decide_service
from oc8.decide.llm import LlmOutcome
from oc8.decide.types import Answer, DecisionRequest, DecisionResult
from oc8.events import sources
from oc8.events.sources import CONDITION_NOT_MET, poll_tick
from oc8.modelrouter.types import Usage
from tests.conftest import AppSessionFactory
from tests.events.polled import FakePoller, baseline_then, event, polled_setup, register
from tests.events.test_precondition_fire import (  # noqa: F401 -- autouse fixtures
    CONDITION,
    _cursor,
    _due,
    _kek,
    _own_sources,
    _pushed_setup,
    _pushed_trigger,
    _queue,
    _runs,
    _trigger,
)

pytestmark = pytest.mark.asyncio


@dataclass
class _Adapter:
    """The decision provider: answers ``holds`` with `p_yes`, or hangs."""

    p_yes: float
    delay: float = 0.0
    calls: list[DecisionRequest] = field(default_factory=list)

    async def decide(self, req: DecisionRequest) -> DecisionResult:
        self.calls.append(req)
        if self.delay:
            await asyncio.sleep(self.delay)
        p = self.p_yes
        return DecisionResult(
            answers={"holds": Answer(p >= 0.5, max(p, 1 - p), {"yes": p, "no": 1 - p}, "decision")},
            provider="typesafe",
            model=req.model,
            tokens_in=12,
        )


@dataclass
class _Llm:
    """The LLM path (`answer_with_llm`): answers ``holds`` with `answer`."""

    answer: Answer | None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def __call__(self, db: Any, **kwargs: Any) -> LlmOutcome:
        self.calls.append(kwargs)
        return LlmOutcome(
            answers=dict.fromkeys(kwargs["questions"], self.answer),
            usage=Usage(tokens_in=30, tokens_out=4),
            provider="ollama",
            model="qwen-small",
        )


def _install(monkeypatch: pytest.MonkeyPatch, adapter: _Adapter, llm: _Llm) -> list[str]:
    built: list[str] = []

    def build(name: str, *_a: Any, **_k: Any) -> _Adapter:
        built.append(name)
        return adapter

    # No strict BYOK: the tests are about locality and thresholds, not keys.
    monkeypatch.setattr(get_settings(), "require_tenant_model_key", False)
    monkeypatch.setattr(decide_service, "build_decision_adapter", build)
    monkeypatch.setattr(decide_service, "answer_with_llm", llm)
    return built


async def _configure(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    agent_provider: str = "openai",
    threshold: float | None = None,
) -> None:
    """A cloud decision model for the tenant, and the agent pinned to a model
    on `agent_provider`."""
    async with app_session(tenant) as db:
        decision = m.ModelConfig(
            tenant_id=tenant,
            provider="typesafe",
            model="jev-latest",
            locality="cloud",
            params={"capability": "decision"},
            chat_enabled=False,
        )
        pinned = m.ModelConfig(
            tenant_id=tenant,
            provider=agent_provider,
            model="pinned",
            locality="local" if agent_provider == "ollama" else "cloud",
        )
        db.add_all([decision, pinned])
        await db.flush()
        org = await db.get(m.Organization, tenant)
        assert org is not None
        settings: dict[str, Any] = {**(org.settings or {}), "decision_model_id": str(decision.id)}
        if threshold is not None:
            settings["decision_thresholds"] = {"trigger.precondition": threshold}
        org.settings = settings
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.model_config_id = pinned.id


async def _decision_audits(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.scalars(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant, m.AuditEvent.category == "decision"
                    )
                )
            ).all()
        )


async def _poll_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, **configure: Any
) -> tuple[Any, uuid.UUID]:
    polled = await polled_setup(app_session)
    await _configure(app_session, polled.tenant, polled.agent_id, **configure)
    register(polled, FakePoller(baseline_then(lambda _c: [event(1)])))
    trigger_id = await _trigger(app_session, polled)
    await poll_tick()  # baseline
    await _due(app_session, polled.tenant)
    await poll_tick()
    return polled, trigger_id


@pytest.mark.parametrize(
    ("p_yes", "threshold", "skips"),
    [(0.05, None, True), (0.3, None, False), (0.3, 0.6, True)],
    ids=["confident-no", "unsure-no", "no-over-the-orgs-threshold"],
)
async def test_a_polled_event_is_judged_by_the_real_decide(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    p_yes: float,
    threshold: float | None,
    skips: bool,
) -> None:
    adapter = _Adapter(p_yes)
    llm = _Llm(None)  # the LLM, asked about an unsure "no", has nothing better
    _install(monkeypatch, adapter, llm)

    polled, trigger_id = await _poll_one(app_session, monkeypatch, threshold=threshold)

    [req] = adapter.calls
    assert req.context == "item 1" and req.contains_restricted is False
    runs = await _runs(app_session, polled.tenant)
    row = await _cursor(app_session, polled.tenant, trigger_id)
    [audit] = await _decision_audits(app_session, polled.tenant)
    assert audit.action == "trigger.precondition"
    assert audit.resource["answers"]["holds"]["path"] == "decision"
    assert audit.resource["subject"]["trigger_id"] == str(trigger_id)
    if skips:
        assert runs == []
        assert row.last_skipped == CONDITION_NOT_MET
        assert row.skipped_event_keys == [audit.resource["subject"]["event_key"]]
        assert llm.calls == []
    else:
        assert len(runs) == 1 and row.last_skipped is None
        assert runs[0].idempotency_key == audit.resource["subject"]["event_key"]


@pytest.mark.parametrize(("p_yes", "skips"), [(0.05, True), (0.3, False)])
async def test_a_pushed_event_is_judged_by_the_real_decide(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, p_yes: float, skips: bool
) -> None:
    from tests.events.test_webhook_sources import _body, _http, _post, _url

    adapter = _Adapter(p_yes)
    _install(monkeypatch, adapter, _Llm(None))
    pushed = await _pushed_setup(app_session, monkeypatch)
    await _configure(app_session, pushed.tenant, pushed.agent_id)
    trigger_id = await _pushed_trigger(app_session, pushed, task="Invoices", precondition=CONDITION)

    async with _http() as http:
        got = await _post(http, _url(pushed), _body({"id": "a-1", "text": "lunch is ready"}))

    assert got.status_code == 200
    [req] = adapter.calls
    assert req.context == "lunch is ready"
    runs = await _runs(app_session, pushed.tenant)
    [audit] = await _decision_audits(app_session, pushed.tenant)
    assert audit.resource["subject"]["trigger_id"] == str(trigger_id)
    row = await _cursor(app_session, pushed.tenant, trigger_id)
    if skips:
        assert runs == [] and row.last_skipped == CONDITION_NOT_MET
        assert row.skipped_event_keys == [audit.resource["subject"]["event_key"]]
    else:
        assert len(runs) == 1 and row.last_skipped is None
        assert runs[0].idempotency_key == audit.resource["subject"]["event_key"]


async def test_an_agent_kept_local_is_never_judged_by_a_cloud_decision_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The agent runs on Ollama: its event's summary stays on the network,
    like its task text. The cloud decision model is refused; the agent's
    local model answers, and its confident "no" skips the event."""
    adapter = _Adapter(0.01)
    llm = _Llm(Answer(False, 0.95, None, "llm"))
    built = _install(monkeypatch, adapter, llm)

    polled, trigger_id = await _poll_one(app_session, monkeypatch, agent_provider="ollama")

    assert built == [] and adapter.calls == []
    [call] = llm.calls
    assert call["contains_restricted"] is True
    assert call["model_config"].provider == "ollama"
    assert await _runs(app_session, polled.tenant) == []
    [audit] = await _decision_audits(app_session, polled.tenant)
    assert audit.resource["contains_restricted"] is True
    assert audit.resource["decision_refused"] == "restricted"
    row = await _cursor(app_session, polled.tenant, trigger_id)
    assert row.last_skipped == CONDITION_NOT_MET


async def test_decides_own_deadline_ends_a_hanging_call_before_the_backstop(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision provider that hangs: `decide()`'s own deadline ends the
    call, so its audit row is written, and the run starts -- the outer
    backstop (`PRECONDITION_TIMEOUT_S`) never cuts it short."""
    monkeypatch.setattr(decide_service, "TOTAL_TIMEOUT_S", 0.3)
    monkeypatch.setattr(sources, "PRECONDITION_TIMEOUT_S", 5.0)
    adapter = _Adapter(0.01, delay=60)
    _install(monkeypatch, adapter, _Llm(None))

    loop = asyncio.get_running_loop()
    started = loop.time()
    polled, _trigger_id = await _poll_one(app_session, monkeypatch)

    assert loop.time() - started < 5
    assert len(adapter.calls) == 1
    assert len(await _runs(app_session, polled.tenant)) == 1
    [audit] = await _decision_audits(app_session, polled.tenant)
    assert audit.resource["timed_out"] is True
    assert audit.decision == "no_answer"
