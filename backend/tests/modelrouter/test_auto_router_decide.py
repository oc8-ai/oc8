"""Auto mode's complexity estimate through `decide()` (purpose
``router.complexity``), only when the tenant has a decision model."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event, select

from oc8 import config
from oc8 import models as m
from oc8.decide import service as decide_service
from oc8.decide.types import Answer, Question
from oc8.modelrouter import auto_router
from oc8.modelrouter.auto_router import (
    AUTO_MODEL,
    AUTO_PROVIDER,
    COMPLEXITY_PURPOSE,
    ComplexityTier,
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
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return {"complexity": self.answer}


class _MustNotDecide:
    async def __call__(self, db: Any, **kwargs: Any) -> dict[str, Answer | None]:
        raise AssertionError("decide() must not be called without a decision model")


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
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decide_service, "decide", _MustNotDecide())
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
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    monkeypatch.setattr(decide_service, "decide", _MustNotDecide())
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
