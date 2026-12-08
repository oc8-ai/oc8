"""Auto mode's complexity estimate through `decide()` (purpose
``router.complexity``), only when the tenant has a decision model."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import event, select

from oc8 import config
from oc8 import models as m
from oc8.decide import service as decide_service
from oc8.decide.types import MAX_CONTEXT_CHARS, Answer, Question
from oc8.modelrouter import auto_router
from oc8.modelrouter.auto_router import (
    AUTO_MODEL,
    AUTO_PROVIDER,
    COMPLEXITY_PURPOSE,
    ComplexityTier,
    escalate_auto_router,
    estimate_complexity,
    estimate_complexity_decided,
    resolve_auto_config,
)
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory

_HARD = "Please analyse and refactor this algorithm step by step"


@pytest.fixture
def platform_llm_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = config.get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-test-anthropic", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-openai", raising=False)


class _FakeDecide:
    """Stands in for `oc8.decide.service.decide`."""

    def __init__(self, answer: Answer | None = None, *, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.delay = 0.0
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
        self.calls.append(kwargs)
        if self.delay:
            # Like decide(): the network deadline cuts the call off, and
            # nothing is answered.
            try:
                async with asyncio.timeout(kwargs.get("network_timeout_s")):
                    await asyncio.sleep(self.delay)
            except TimeoutError:
                return {"complexity": None}
        if self.error is not None:
            raise self.error
        return {"complexity": self.answer}


class _MustNotDecide:
    """Records any call: the router swallows what decide() raises, so the
    test checks `calls` is empty (`_no_decide`)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
        self.calls.append(kwargs)
        raise AssertionError("decide() must not be called")


@pytest.fixture
def no_decide(monkeypatch: pytest.MonkeyPatch) -> Iterator[_MustNotDecide]:
    stub = _MustNotDecide()
    monkeypatch.setattr(decide_service, "decide", stub)
    yield stub
    assert stub.calls == [], "decide() must not be called"


def _score(level: int, confidence: float = 0.95) -> Answer:
    return Answer(value=level, confidence=confidence, probabilities=None, path="decision")


async def _tenant(app_session: AppSessionFactory, *, decision: bool) -> uuid.UUID:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        org = m.Organization(
            id=tenant, slug=f"test-{tenant.hex[:12]}", name="Test", tier="standard", region="eu"
        )
        db.add(org)
        await db.flush()
        settings: dict[str, Any] = {}
        if decision:
            cfg = m.ModelConfig(
                tenant_id=tenant,
                provider="typesafe",
                model="jev-latest",
                locality="cloud",
                params={"capability": "decision"},
                chat_enabled=False,
            )
            db.add(cfg)
            await db.flush()
            settings["decision_model_id"] = str(cfg.id)
        org.settings = settings
    return tenant


async def _seed_auto(app_session: AppSessionFactory, tenant: uuid.UUID, **params: Any) -> None:
    async with app_session(tenant) as db:
        tiers = {}
        for name, provider, locality in (
            ("fast", "ollama", "local"),
            ("balanced", "openai", "cloud"),
            ("strong", "anthropic", "cloud"),
        ):
            cfg = m.ModelConfig(
                tenant_id=tenant,
                provider=provider,
                model=name,
                locality=locality,
                display_name=name,
                params={},
            )
            db.add(cfg)
            await db.flush()
            tiers[name] = str(cfg.id)
        db.add(
            m.ModelConfig(
                tenant_id=tenant,
                provider=AUTO_PROVIDER,
                model=AUTO_MODEL,
                locality="cloud",
                display_name="Auto",
                params={"tiers": tiers, **params},
            )
        )


async def _auto(db: Any, tenant: uuid.UUID) -> m.ModelConfig:
    return (
        await db.scalars(
            select(m.ModelConfig).where(
                m.ModelConfig.tenant_id == tenant, m.ModelConfig.provider == AUTO_PROVIDER
            )
        )
    ).one()


@contextmanager
def _count_queries(db: Any) -> Iterator[list[str]]:
    statements: list[str] = []

    def before(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", before)


async def test_without_decision_model_regex_only_and_no_decide_call(
    app_session: AppSessionFactory, no_decide: _MustNotDecide
) -> None:
    tenant = await _tenant(app_session, decision=False)
    async with app_session(tenant) as db:
        tier, source = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text=_HARD, needs_vision=False, attached_chars=0
        )
        assert (tier, source) == (estimate_complexity(turn_text=_HARD), "regex")

        # The organisation is what tells: while the session holds it, the
        # check costs no query at all, and otherwise one primary-key read.
        org = await db.get(m.Organization, tenant)
        assert org is not None
        with _count_queries(db) as statements:
            await estimate_complexity_decided(
                db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
            )
        assert statements == []

    async with app_session(tenant) as db:
        with _count_queries(db) as statements:
            await estimate_complexity_decided(
                db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
            )
        assert len(statements) == 1
        assert "organization" in statements[0].lower()


async def test_without_decision_model_resolve_routes_on_regex(
    app_session: AppSessionFactory, no_decide: _MustNotDecide, platform_llm_keys: None
) -> None:
    tenant = await _tenant(app_session, decision=False)
    await _seed_auto(app_session, tenant)
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        _concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, turn_text="hi"
        )
    assert decision.tier == "fast"
    assert decision.signals["complexity_source"] == "regex"
    assert "decision_would_tier" not in decision.signals


@pytest.mark.parametrize(
    ("level", "tier"),
    [
        (1, ComplexityTier.FAST),
        (2, ComplexityTier.FAST),
        (3, ComplexityTier.BALANCED),
        (4, ComplexityTier.STRONG),
        (5, ComplexityTier.STRONG),
    ],
)
async def test_score_maps_to_tiers(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    level: int,
    tier: ComplexityTier,
) -> None:
    fake = _FakeDecide(_score(level))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
        )
    assert got == (tier, "decision")
    [call] = fake.calls
    assert call["tenant_id"] == tenant
    assert call["purpose"] == COMPLEXITY_PURPOSE == "router.complexity"
    assert call["context"] == "hi"
    assert call["llm_fallback"] is False
    assert call["contains_restricted"] is False
    assert call["network_timeout_s"] == auto_router.COMPLEXITY_DECISION_TIMEOUT_S == 4.0
    assert call["record_in_background"] is True
    assert call["questions"] == {
        "complexity": Question(
            "score",
            "How much reasoning does answering this need? "
            "1 = trivial lookup, 5 = deep multi-step analysis.",
            levels=5,
        )
    }


@pytest.mark.parametrize(
    "fake",
    [
        _FakeDecide(None),
        # Below the purpose's threshold (0.8 by default): not trusted.
        _FakeDecide(_score(1, confidence=0.6)),
        _FakeDecide(error=RuntimeError("boom")),
        # Out of scale or of the wrong type: never a guess.
        _FakeDecide(Answer(value=9, confidence=0.99, probabilities=None, path="decision")),
        _FakeDecide(Answer(value=True, confidence=0.99, probabilities=None, path="decision")),
    ],
    ids=["none", "unsure", "error", "out_of_scale", "wrong_type"],
)
async def test_none_answer_falls_back_to_regex(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fake: _FakeDecide
) -> None:
    fake.calls.clear()
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text=_HARD, needs_vision=False, attached_chars=0
        )
    assert got == (estimate_complexity(turn_text=_HARD), "regex")
    assert len(fake.calls) == 1


async def test_a_slow_decision_never_holds_the_turn_past_the_cap(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeDecide(_score(5))
    fake.delay = 5.0
    monkeypatch.setattr(decide_service, "decide", fake)
    monkeypatch.setattr(auto_router, "COMPLEXITY_DECISION_TIMEOUT_S", 0.2)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        loop = asyncio.get_running_loop()
        started = loop.time()
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
        )
        assert loop.time() - started < 1.0
        # The caller's session is untouched and still usable.
        assert (await db.get(m.Organization, tenant)) is not None
    assert got == (ComplexityTier.FAST, "regex")


async def test_restricted_content_is_passed_on_to_decide(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # decide() applies the router's locality rule; a refused cloud decision
    # model gives None, and the regex answers.
    fake = _FakeDecide(None)
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db,
            tenant_id=tenant,
            turn_text="hi",
            needs_vision=False,
            attached_chars=0,
            contains_restricted=True,
        )
    assert got == (ComplexityTier.FAST, "regex")
    assert fake.calls[0]["contains_restricted"] is True


async def test_vision_floor_kept(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decide_service, "decide", _FakeDecide(_score(1)))
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=True, attached_chars=0
        )
    assert got == (ComplexityTier.BALANCED, "decision")


@pytest.mark.parametrize("params", [{"decision_shadow": True}, {}], ids=["on", "default"])
async def test_shadow_records_decision_tier_but_routes_regex(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_llm_keys: None,
    params: dict[str, Any],
) -> None:
    monkeypatch.setattr(decide_service, "decide", _FakeDecide(_score(5)))
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, **params)
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        _concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, turn_text="hi"
        )
        await flush_audit(db)
        events = (
            await db.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant, m.AuditEvent.action == "auto_route"
                )
            )
        ).all()
    assert decision.tier == "fast"
    assert decision.signals["desired"] == "fast"
    assert decision.signals["complexity_source"] == "regex"
    assert decision.signals["decision_would_tier"] == "strong"
    assert events[-1].resource["decision_would_tier"] == "strong"


async def test_without_shadow_the_decided_tier_routes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    monkeypatch.setattr(decide_service, "decide", _FakeDecide(_score(5)))
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, decision_shadow=False)
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        _concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, turn_text="hi"
        )
    assert decision.tier == "strong"
    assert decision.signals["desired"] == "strong"
    assert decision.signals["complexity_source"] == "decision"
    assert "decision_would_tier" not in decision.signals


@dataclass
class _FakeRun:
    """Stand-in for an AgentRun's context, where the router keeps its state."""

    context: dict[str, Any] = field(default_factory=dict)


async def test_a_multi_step_run_asks_decide_once(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    fake = _FakeDecide(_score(5))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, decision_shadow=False)
    run = _FakeRun()
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        for _step in range(3):
            _concrete, decision = await resolve_auto_config(
                db,
                auto,
                tenant_id=tenant,
                agent_id=None,
                run=run,  # type: ignore[arg-type]
                turn_text="hi",
            )
            assert decision.tier == "strong"
            assert decision.signals["complexity_source"] == "decision"
    assert len(fake.calls) == 1
    cached = run.context["auto_router"]["complexity"]
    assert cached["source"] == "decision"
    assert cached["tier"] == "strong"
    assert "hi" not in str(cached)


async def test_a_new_turn_text_is_asked_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeDecide(_score(3))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    state: dict[str, Any] = {}
    async with app_session(tenant) as db:
        for text in ("hi", "hi", "something else"):
            await estimate_complexity_decided(
                db,
                tenant_id=tenant,
                turn_text=text,
                needs_vision=False,
                attached_chars=0,
                cache=state,
            )
    assert [c["context"] for c in fake.calls] == ["hi", "something else"]


async def test_an_escalation_reuses_the_cached_result(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    fake = _FakeDecide(_score(1))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, decision_shadow=False)
    run = _FakeRun()
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        _c, first = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,
            turn_text="hi",  # type: ignore[arg-type]
        )
        assert first.tier == "fast"
        bumped = await escalate_auto_router(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,  # type: ignore[arg-type]
            reason="tool_error",
            turn_text="hi",
        )
    assert bumped is not None
    assert bumped[1].tier == "balanced"
    assert len(fake.calls) == 1
    assert run.context["auto_router"]["complexity"]["source"] == "decision"


async def test_without_decision_model_the_second_step_reads_no_org(
    app_session: AppSessionFactory, no_decide: _MustNotDecide, platform_llm_keys: None
) -> None:
    tenant = await _tenant(app_session, decision=False)
    await _seed_auto(app_session, tenant)
    run = _FakeRun()
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,
            turn_text="hi",  # type: ignore[arg-type]
        )
        assert run.context["auto_router"]["decision_model"] is False
        with _count_queries(db) as statements:
            await resolve_auto_config(
                db,
                auto,
                tenant_id=tenant,
                agent_id=None,
                run=run,
                turn_text="other",  # type: ignore[arg-type]
            )
    assert not [s for s in statements if "from organization" in s.lower()]


async def test_shadow_waits_for_the_shorter_cap(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    assert auto_router.COMPLEXITY_SHADOW_TIMEOUT_S == 1.5
    fake = _FakeDecide(_score(5))
    fake.delay = 2.0
    monkeypatch.setattr(decide_service, "decide", fake)
    monkeypatch.setattr(auto_router, "COMPLEXITY_DECISION_TIMEOUT_S", 10.0)
    monkeypatch.setattr(auto_router, "COMPLEXITY_SHADOW_TIMEOUT_S", 0.2)
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, decision_shadow=True)
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        loop = asyncio.get_running_loop()
        started = loop.time()
        _c, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, turn_text="hi"
        )
        assert loop.time() - started < 1.5
    assert decision.tier == "fast"
    assert "decision_would_tier" not in decision.signals


async def test_the_agent_is_passed_to_decide(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    fake = _FakeDecide(_score(3))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    await _seed_auto(app_session, tenant, decision_shadow=False)
    department = uuid.uuid4()
    async with app_session(tenant) as db:
        agent = m.Agent(tenant_id=tenant, department_id=department, name="Router")
        db.add(agent)
    async with app_session(tenant) as db:
        auto = await _auto(db, tenant)
        loaded = await db.get(m.Agent, agent.id)
        await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=agent.id, agent=loaded, turn_text="hi"
        )
    [call] = fake.calls
    assert call["agent"] is not None
    assert call["agent"].id == agent.id
    assert call["agent"].department_id == department


async def test_a_large_attachment_keeps_its_floor(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The decision model reads the text only, never the attached files.
    monkeypatch.setattr(decide_service, "decide", _FakeDecide(_score(1)))
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        tier, _source = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=50_000
        )
    assert tier == ComplexityTier.STRONG


async def test_a_turn_longer_than_the_decision_cap_is_not_asked(
    app_session: AppSessionFactory, no_decide: _MustNotDecide
) -> None:
    # A cut context is never trusted without the LLM: asking is pure cost.
    tenant = await _tenant(app_session, decision=True)
    text = "word " * (MAX_CONTEXT_CHARS // 5 + 1)  # past what the decision model reads
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text=text, needs_vision=False, attached_chars=0
        )
    assert got == (estimate_complexity(turn_text=text), "regex")


async def test_with_every_decision_slot_taken_the_regex_answers(
    app_session: AppSessionFactory, no_decide: _MustNotDecide
) -> None:
    """Auto shares the process's decision slots with trigger preconditions
    and never waits for one: all taken, the regex answers at once."""
    from oc8.decide.slots import decision_slots

    tenant = await _tenant(app_session, decision=True)
    slots = decision_slots()
    held = 0
    while not slots.locked():
        await slots.acquire()
        held += 1
    try:
        async with app_session(tenant) as db:
            got = await estimate_complexity_decided(
                db, tenant_id=tenant, turn_text=_HARD, needs_vision=False, attached_chars=0
            )
    finally:
        for _ in range(held):
            slots.release()
    assert got == (estimate_complexity(turn_text=_HARD), "regex")


async def test_a_decision_holds_a_slot_until_it_ends(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.decide.slots import decision_slots

    seen: list[bool] = []

    class _Watching(_FakeDecide):
        async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
            seen.append(decision_slots()._value < config.get_settings().decision_max_concurrency)  # type: ignore[attr-defined]
            return await super().__call__(db, **kwargs)

    monkeypatch.setattr(decide_service, "decide", _Watching(_score(4)))
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
        )
    assert got == (ComplexityTier.STRONG, "decision")
    assert seen == [True]
    await asyncio.sleep(0)
    assert not decision_slots().locked()
    assert decision_slots()._value == config.get_settings().decision_max_concurrency  # type: ignore[attr-defined]


async def test_the_run_is_the_audits_subject(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeDecide(_score(3))
    monkeypatch.setattr(decide_service, "decide", fake)
    tenant = await _tenant(app_session, decision=True)
    run_id = uuid.uuid4()
    async with app_session(tenant) as db:
        await estimate_complexity_decided(
            db,
            tenant_id=tenant,
            turn_text="hi",
            needs_vision=False,
            attached_chars=0,
            run_id=run_id,
        )
    [call] = fake.calls
    assert call["subject"] == {"run_id": str(run_id)}


async def test_restricted_text_never_reaches_a_cloud_decision_model_through_real_decide(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real `decide()`, a cloud decision model and restricted text: the
    router's guard refuses it before any adapter is built, and the regex
    answers."""
    built: list[str] = []

    def build(name: str, *_a: Any, **_k: Any) -> Any:
        built.append(name)
        raise AssertionError("restricted text reached the cloud decision model")

    monkeypatch.setattr(decide_service, "build_decision_adapter", build)
    # No strict BYOK: the locality rule, not a missing key, is what refuses.
    monkeypatch.setattr(config.get_settings(), "require_tenant_model_key", False)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        got = await estimate_complexity_decided(
            db,
            tenant_id=tenant,
            turn_text=_HARD,
            needs_vision=False,
            attached_chars=0,
            contains_restricted=True,
        )
    assert got == (estimate_complexity(turn_text=_HARD), "regex")
    assert built == []
    await decide_service.wait_for_recordings()
    async with app_session(tenant) as db:
        [audit] = (
            await db.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant, m.AuditEvent.category == "decision"
                )
            )
        ).all()
    assert audit.action == COMPLEXITY_PURPOSE
    assert audit.resource["contains_restricted"] is True
    assert audit.resource["decision_refused"] == "restricted"


class _FakeDecisionAdapter:
    """A decision provider, for the real `decide()`."""

    def __init__(self, level: int, *, delay: float = 0.0) -> None:
        self.level = level
        self.delay = delay
        self.calls = 0

    async def decide(self, req: Any) -> Any:
        from oc8.decide.types import DecisionResult

        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        return DecisionResult(
            answers={"complexity": _score(self.level)},
            provider="typesafe",
            model=req.model,
            tokens_in=12,
        )


def _real_decide(monkeypatch: pytest.MonkeyPatch, adapter: _FakeDecisionAdapter) -> None:
    monkeypatch.setattr(decide_service, "build_decision_adapter", lambda *_a, **_k: adapter)
    monkeypatch.setattr(config.get_settings(), "require_tenant_model_key", False)


async def test_auto_with_a_decision_model_uses_the_turns_session_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real `decide()` runs on the turn's session: no session of its own
    and no other pooled connection until the network call is over; only
    then one short session writes the usage and the audit, and commits."""
    import oc8.db.session as db_session

    log: list[str] = []

    class _Logged(_FakeDecisionAdapter):
        async def decide(self, req: Any) -> Any:
            log.append("dispatch")
            return await super().decide(req)

    adapter = _Logged(5)
    _real_decide(monkeypatch, adapter)
    real_tenant_session = db_session.tenant_session

    def spy(tenant_id: uuid.UUID, *args: Any, **kwargs: Any) -> Any:
        log.append("session")
        return real_tenant_session(tenant_id, *args, **kwargs)

    monkeypatch.setattr(db_session, "tenant_session", spy)
    monkeypatch.setattr(decide_service, "tenant_session", spy)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        await db.execute(select(m.Organization.id))  # the turn holds its connection
        pool = db.bind.sync_engine.pool

        def on_checkout(*_a: Any) -> None:
            log.append("checkout")

        event.listen(pool, "checkout", on_checkout)
        try:
            got = await estimate_complexity_decided(
                db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
            )
        finally:
            event.remove(pool, "checkout", on_checkout)
    assert got == (ComplexityTier.STRONG, "decision")
    assert adapter.calls == 1
    # Nothing but the turn's own connection before and during the dispatch;
    # afterwards exactly one session, the write.
    assert log[0] == "dispatch"
    await decide_service.wait_for_recordings()
    assert log.count("session") == 1
    async with app_session(tenant) as db:
        [audit] = (
            await db.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant, m.AuditEvent.category == "decision"
                )
            )
        ).all()
    assert audit.action == COMPLEXITY_PURPOSE
    assert audit.decision == "answered"


async def test_a_dispatch_timeout_falls_back_to_regex_and_keeps_the_turns_session(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real `decide()` with a slow decision model: the cap cuts off the
    network call, the regex answers, the turn's session still queries and
    commits, and the cut-off call is audited as timed out."""
    adapter = _FakeDecisionAdapter(5, delay=30)
    _real_decide(monkeypatch, adapter)
    monkeypatch.setattr(auto_router, "COMPLEXITY_DECISION_TIMEOUT_S", 0.2)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        loop = asyncio.get_running_loop()
        started = loop.time()
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text=_HARD, needs_vision=False, attached_chars=0
        )
        assert loop.time() - started < 3.0
        assert (await db.execute(select(m.Organization.id))).first() is not None
        await db.commit()
    assert got == (estimate_complexity(turn_text=_HARD), "regex")
    assert adapter.calls == 1
    from oc8.decide.slots import decision_slots

    assert decision_slots()._value == config.get_settings().decision_max_concurrency  # type: ignore[attr-defined]
    await decide_service.wait_for_recordings()
    async with app_session(tenant) as db:
        [audit] = (
            await db.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant, m.AuditEvent.category == "decision"
                )
            )
        ).all()
    assert audit.resource["timed_out"] is True
    assert audit.decision == "no_answer"


async def test_auto_never_waits_for_the_usage_and_audit_write(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the pool under pressure the write after the dispatch may wait for
    a connection. Auto's turn does not: it returns within its cap with its
    slot released, and the usage row and audit event appear afterwards."""
    from oc8.decide.slots import decision_slots
    from oc8.models.ops import TokenUsageRecord

    adapter = _FakeDecisionAdapter(5)
    _real_decide(monkeypatch, adapter)
    monkeypatch.setattr(auto_router, "COMPLEXITY_DECISION_TIMEOUT_S", 0.5)
    gate = asyncio.Event()
    real_record = decide_service._record

    async def blocked_record(*args: Any, **kwargs: Any) -> None:
        await gate.wait()
        await real_record(*args, **kwargs)

    monkeypatch.setattr(decide_service, "_record", blocked_record)
    tenant = await _tenant(app_session, decision=True)
    async with app_session(tenant) as db:
        loop = asyncio.get_running_loop()
        started = loop.time()
        got = await estimate_complexity_decided(
            db, tenant_id=tenant, turn_text="hi", needs_vision=False, attached_chars=0
        )
        assert loop.time() - started < 0.5
    assert got == (ComplexityTier.STRONG, "decision")
    # The slot is free while the write still waits.
    assert decision_slots()._value == config.get_settings().decision_max_concurrency  # type: ignore[attr-defined]
    assert len(decide_service._RECORDING) == 1

    gate.set()
    await decide_service.wait_for_recordings()
    assert not decide_service._RECORDING
    async with app_session(tenant) as db:
        [audit] = (
            await db.scalars(
                select(m.AuditEvent).where(
                    m.AuditEvent.tenant_id == tenant, m.AuditEvent.category == "decision"
                )
            )
        ).all()
        [row] = (
            await db.scalars(select(TokenUsageRecord).where(TokenUsageRecord.tenant_id == tenant))
        ).all()
    assert audit.action == COMPLEXITY_PURPOSE and audit.decision == "answered"
    assert (row.provider, row.tokens_in) == ("typesafe", 12)


async def test_a_full_write_backlog_means_the_regex_and_no_provider_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the background write backlog at its cap Auto does not ask the
    decision model at all (as with no free slot): no call, nothing to meter."""
    adapter = _FakeDecisionAdapter(5)
    _real_decide(monkeypatch, adapter)
    monkeypatch.setattr(decide_service, "MAX_BACKGROUND_RECORDINGS", 1)
    tenant = await _tenant(app_session, decision=True)
    gate = asyncio.Event()
    blocker = asyncio.create_task(gate.wait())
    decide_service._RECORDING.add(blocker)  # type: ignore[arg-type]
    blocker.add_done_callback(decide_service._recorded)  # type: ignore[arg-type]
    try:
        async with app_session(tenant) as db:
            got = await estimate_complexity_decided(
                db, tenant_id=tenant, turn_text=_HARD, needs_vision=False, attached_chars=0
            )
    finally:
        gate.set()
        await decide_service.wait_for_recordings()
    assert got == (estimate_complexity(turn_text=_HARD), "regex")
    assert adapter.calls == 0
    from oc8.decide.slots import decision_slots

    assert decision_slots()._value == config.get_settings().decision_max_concurrency  # type: ignore[attr-defined]
