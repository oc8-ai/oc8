"""Auto LLM routing: tiers, escalation latch, shadow audit, cascade, preference."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import config
from oc8 import models as m
from oc8.constants import ACME_TENANT_ID
from oc8.modelrouter.auto_router import (
    AUTO_MODEL,
    AUTO_PROVIDER,
    AutoRouterError,
    ComplexityTier,
    agent_affinity,
    answer_looks_uncertain,
    cascade_should_escalate,
    escalate_auto_router,
    estimate_complexity,
    preference_examples_for,
    preference_score,
    record_preference_label,
    remember_agent_route,
    resolve_auto_config,
    store_agent_affinity,
    strongest_connected_tier,
    turn_signals,
)
from oc8.modelrouter.types import NeutralMessage, NeutralTool
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory


@dataclass
class _FakeRun:
    """Stand-in for AgentRun.context latching without FK plumbing."""

    context: dict[str, Any] = field(default_factory=dict)


@pytest.fixture
def platform_llm_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cloud tiers need a key (tenant BYOK or platform) to count as connected."""
    settings = config.get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "sk-test-anthropic", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-openai", raising=False)


def test_estimate_complexity_fast_for_short_prompt() -> None:
    assert estimate_complexity(turn_text="Hi") == ComplexityTier.FAST


@pytest.mark.parametrize(
    "question",
    ["Wie viel Budget ist noch übrig?", "What time is it?", "Zeig mir meine offenen Aufgaben"],
)
def test_a_short_plain_question_is_fast(question: str) -> None:
    assert estimate_complexity(turn_text=question) == ComplexityTier.FAST


@pytest.mark.parametrize(
    "request_text",
    [
        "Analysiere die Umsätze im Q3 und vergleiche sie mit dem Vorjahr",
        "Please compare the two offers and evaluate the risks",
        "Bewerte den Vertrag rechtlich",
        "Erkläre das Schritt für Schritt",
        "BEGRÜNDE deine Entscheidung",
        # Typed without umlauts, and with a decomposed umlaut (u + U+0308) as
        # a paste from macOS can carry it.
        "Begruende deine Entscheidung",
        "Begru\u0308nde deine Entscheidung",
        "Entwirf ein Sicherheitskonzept für die Migration",
        "Analyze the churn numbers",
    ],
)
def test_a_reasoning_keyword_raises_to_at_least_balanced(request_text: str) -> None:
    assert estimate_complexity(turn_text=request_text) in (
        ComplexityTier.BALANCED,
        ComplexityTier.STRONG,
    )


@pytest.mark.parametrize(
    "text",
    [
        # A keyword is a whole word, not a fragment of another one.
        "Is the room designated for us?",
        "Wer ist heute im Büro?",
        "Wann kommt die Lieferung an?",
    ],
)
def test_keywords_match_on_word_boundaries(text: str) -> None:
    assert estimate_complexity(turn_text=text) == ComplexityTier.FAST


def test_a_long_pasted_input_is_strong_on_its_own() -> None:
    pasted = "Fasse zusammen:\n" + ("Lorem ipsum dolor sit amet. " * 600)
    assert len(pasted) > 15_000
    assert estimate_complexity(turn_text=pasted) == ComplexityTier.STRONG


def test_keywords_length_and_code_add_up_to_strong() -> None:
    text = (
        "Please analyse and refactor this algorithm step by step\n```python\n"
        + ("x = 1\n" * 900)
        + "```"
    )
    assert estimate_complexity(turn_text=text) == ComplexityTier.STRONG


def test_code_and_vision_each_count() -> None:
    assert estimate_complexity(turn_text="was ist das?", needs_vision=True) == (
        ComplexityTier.BALANCED
    )
    with_code = "Warum schlägt das fehl?\n```\nprint(1)\n```\n" + ("y" * 900)
    assert estimate_complexity(turn_text=with_code) == ComplexityTier.BALANCED


def test_answer_looks_uncertain() -> None:
    assert answer_looks_uncertain("short") is True
    assert answer_looks_uncertain("I'm not sure about the right approach here.") is True
    assert (
        answer_looks_uncertain(
            "Here is a clear, confident answer with enough detail to pass the length check."
        )
        is False
    )


def test_preference_score_blends_examples() -> None:
    score = preference_score(
        messages=[NeutralMessage(role="user", content="security compliance audit legal")],
        examples=[
            {"text": "security compliance legal audit", "needs_strong": True},
            {"text": "hello world greeting", "needs_strong": False},
        ],
    )
    assert score is not None and score >= 0.55


async def _seed_tiers(
    db, tenant: uuid.UUID
) -> tuple[m.ModelConfig, m.ModelConfig, m.ModelConfig, m.ModelConfig]:
    fast = m.ModelConfig(
        tenant_id=tenant,
        provider="ollama",
        model="fast",
        locality="local",
        display_name="Fast",
        params={},
    )
    balanced = m.ModelConfig(
        tenant_id=tenant,
        provider="openai",
        model="balanced",
        locality="cloud",
        display_name="Balanced",
        params={},
    )
    strong = m.ModelConfig(
        tenant_id=tenant,
        provider="anthropic",
        model="strong",
        locality="cloud",
        display_name="Strong",
        params={"supports_vision": True},
    )
    db.add_all([fast, balanced, strong])
    await db.flush()
    auto = m.ModelConfig(
        tenant_id=tenant,
        provider=AUTO_PROVIDER,
        model=AUTO_MODEL,
        locality="cloud",
        display_name="Auto",
        params={
            "tiers": {
                "fast": str(fast.id),
                "balanced": str(balanced.id),
                "strong": str(strong.id),
            }
        },
    )
    db.add(auto)
    await db.flush()
    return auto, fast, balanced, strong


@pytest.mark.asyncio
async def test_resolve_picks_fast_and_audits(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, _balanced, _strong = await _seed_tiers(db, tenant)
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=[NeutralMessage(role="user", content="hi")],
            tools=[],
        )
        assert concrete.id == fast.id
        assert decision.tier == "fast"
        await flush_audit(db)  # staged audit events reach the chain at commit
        events = (
            (
                await db.execute(
                    select(m.AuditEvent).where(
                        m.AuditEvent.tenant_id == tenant,
                        m.AuditEvent.action == "auto_route",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert events
        assert events[-1].resource["tier"] == "fast"
        assert events[-1].category == "model_router"


@pytest.mark.asyncio
async def test_session_affinity_and_escalation(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, balanced, strong = await _seed_tiers(db, tenant)
        run = _FakeRun()
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,  # type: ignore[arg-type]
            messages=[NeutralMessage(role="user", content="hi")],
        )
        assert concrete.id == fast.id
        assert decision.tier == "fast"

        concrete2, decision2 = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,  # type: ignore[arg-type]
            messages=[NeutralMessage(role="user", content="hi again")],
        )
        assert concrete2.id == fast.id
        assert decision2.reason == "session_affinity"

        bumped = await escalate_auto_router(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,  # type: ignore[arg-type]
            reason="tool_error",
            messages=[NeutralMessage(role="user", content="hi")],
        )
        assert bumped is not None
        concrete3, decision3 = bumped
        assert concrete3.id == balanced.id
        assert decision3.escalated is True

        bumped2 = await escalate_auto_router(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=run,  # type: ignore[arg-type]
            reason="cascade_verify",
            messages=[NeutralMessage(role="user", content="hi")],
        )
        assert bumped2 is not None
        assert bumped2[0].id == strong.id


@pytest.mark.asyncio
async def test_shadow_only_logs_would_tier(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, balanced, _strong = await _seed_tiers(db, tenant)
        auto.params = {**(auto.params or {}), "shadow_only": True}
        await db.flush()

        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=_FakeRun(),  # type: ignore[arg-type]
            messages=[
                NeutralMessage(
                    role="user",
                    content="Please analyse and refactor this algorithm " + ("x" * 15_000),
                )
            ],
            tools=[NeutralTool(name="t", description="d", parameters={"type": "object"})],
        )
        assert decision.shadow_would_tier == "strong"
        assert decision.reason == "shadow_only"
        assert concrete.id == balanced.id


@pytest.mark.asyncio
async def test_preference_router_raises_tier(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, _balanced, strong = await _seed_tiers(db, tenant)
        auto.params = {
            **(auto.params or {}),
            "preference_router": True,
            "preference_examples": [
                {"text": "security compliance legal audit", "needs_strong": True},
            ],
        }
        await db.flush()
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=[
                NeutralMessage(role="user", content="security compliance legal audit please")
            ],
        )
        assert concrete.id == strong.id
        assert decision.preference_score is not None
        assert decision.preference_score >= 0.55


@pytest.mark.asyncio
async def test_restricted_forces_local_tier(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, _balanced, _strong = await _seed_tiers(db, tenant)
        concrete, _decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=[
                NeutralMessage(
                    role="user",
                    content="Please analyse and refactor this algorithm " + ("x" * 5000),
                )
            ],
            tools=[NeutralTool(name="t", description="d", parameters={"type": "object"})],
            contains_restricted=True,
        )
        assert concrete.id == fast.id
        assert concrete.locality == "local"
        # Capability filter already dropped cloud tiers; reason stays complexity.


@pytest.mark.asyncio
async def test_skips_unconnected_and_unhealthy_cloud_tiers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cloud tiers without a key, or with health=error, must never be selected."""
    settings = config.get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "", raising=False)

    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, balanced, _strong = await _seed_tiers(db, tenant)
        # Explicitly unhealthy even if a key appeared later.
        balanced.health = {"status": "error", "error": "key rejected"}
        # _strong has no platform/tenant key → not connected
        await db.flush()

        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=[
                NeutralMessage(
                    role="user",
                    content="Please analyse and refactor this algorithm " + ("x" * 5000),
                )
            ],
            tools=[NeutralTool(name="t", description="d", parameters={"type": "object"})],
        )
        assert concrete.id == fast.id
        assert concrete.provider == "ollama"
        assert decision.tier == "fast"


@pytest.mark.asyncio
async def test_errors_when_no_connected_tiers(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = config.get_settings()
    monkeypatch.setattr(settings, "anthropic_api_key", "", raising=False)
    monkeypatch.setattr(settings, "openai_api_key", "", raising=False)

    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, balanced, strong = await _seed_tiers(db, tenant)
        # Only cloud tiers, none connected.
        auto.params = {
            "tiers": {
                "balanced": str(balanced.id),
                "strong": str(strong.id),
            }
        }
        await db.flush()
        with pytest.raises(AutoRouterError, match="no connected models"):
            await resolve_auto_config(
                db,
                auto,
                tenant_id=tenant,
                agent_id=None,
                run=None,
                messages=[NeutralMessage(role="user", content="hi")],
            )


@pytest.mark.asyncio
async def test_cascade_self_check_escalates_when_inadequate(
    app_session: AppSessionFactory,
    platform_llm_keys: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))

    class _InadequateRouter:
        async def complete(self, req: Any) -> Any:
            from oc8.modelrouter import CompletionResult, Usage

            return CompletionResult(
                text='{"adequate": false, "reason": "missing steps"}',
                tool_calls=[],
                usage=Usage(tokens_in=1, tokens_out=1),
                stop_reason="stop",
                provider=req.provider,
                model=req.model,
            )

    monkeypatch.setattr("oc8.modelrouter.get_model_router", lambda: _InadequateRouter())

    async with app_session(tenant) as db:
        _auto, _fast, balanced, _strong = await _seed_tiers(db, tenant)
        long_ok = (
            "Here is a long draft answer that passes the length heuristic but "
            "should still be rejected by the self-check for missing steps."
        )
        verdict = await cascade_should_escalate(
            db,
            tenant_id=tenant,
            agent_id=None,
            answer=long_ok,
            messages=[NeutralMessage(role="user", content="Explain the migration plan")],
            verifier_config=balanced,
        )
        assert verdict.escalate is True
        assert verdict.via == "self_check"
        assert "missing" in verdict.reason.lower() or verdict.reason == "inadequate"


@pytest.mark.asyncio
async def test_cascade_self_check_keeps_adequate_answer(
    app_session: AppSessionFactory,
    platform_llm_keys: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))

    class _AdequateRouter:
        async def complete(self, req: Any) -> Any:
            from oc8.modelrouter import CompletionResult, Usage

            return CompletionResult(
                text='{"adequate": true, "reason": "covers the ask"}',
                tool_calls=[],
                usage=Usage(tokens_in=1, tokens_out=1),
                stop_reason="stop",
                provider=req.provider,
                model=req.model,
            )

    monkeypatch.setattr("oc8.modelrouter.get_model_router", lambda: _AdequateRouter())

    async with app_session(tenant) as db:
        _auto, _fast, balanced, _strong = await _seed_tiers(db, tenant)
        long_ok = (
            "Here is a long draft answer that passes the length heuristic and "
            "is judged adequate by the self-check, so no escalate."
        )
        verdict = await cascade_should_escalate(
            db,
            tenant_id=tenant,
            agent_id=None,
            answer=long_ok,
            messages=[NeutralMessage(role="user", content="Say hello politely")],
            verifier_config=balanced,
        )
        assert verdict.escalate is False
        assert verdict.via == "self_check"


def test_cascade_heuristic_still_short_circuits() -> None:
    # No async / no LLM: short answers escalate via heuristic alone.
    assert answer_looks_uncertain("short") is True


def test_record_preference_label_ring_buffer_and_merge() -> None:
    auto = m.ModelConfig(
        tenant_id=uuid.uuid4(),
        provider=AUTO_PROVIDER,
        model=AUTO_MODEL,
        locality="cloud",
        params={
            "preference_router": True,
            "preference_examples": [{"text": "seed example text here", "needs_strong": False}],
            "tiers": {"fast": str(uuid.uuid4())},
        },
    )
    msgs = [
        NeutralMessage(
            role="user",
            content="Please migrate the billing schema carefully and verify constraints",
        )
    ]
    assert record_preference_label(
        auto, messages=msgs, needs_strong=True, source="cascade:self_check"
    )
    assert record_preference_label(
        auto,
        messages=[
            NeutralMessage(role="user", content="Just say hello to the customer politely today")
        ],
        needs_strong=False,
        source="task_success_weak",
    )
    learned = auto.params["preference_learned"]
    assert len(learned) == 2
    assert learned[0]["needs_strong"] is True
    merged = preference_examples_for(auto)
    assert len(merged) == 3  # 1 seed + 2 learned


@pytest.mark.asyncio
async def test_learned_preference_raises_tier_on_similar_prompt(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, _balanced, strong = await _seed_tiers(db, tenant)
        auto.params = {
            **(auto.params or {}),
            "preference_router": True,
            "preference_learned": [
                {
                    "text": "migrate billing schema carefully verify constraints",
                    "needs_strong": True,
                    "source": "cascade:self_check",
                }
            ],
        }
        await db.flush()
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=[
                NeutralMessage(
                    role="user",
                    content="Please migrate the billing schema carefully and verify constraints",
                )
            ],
        )
        assert concrete.id == strong.id
        assert decision.preference_score is not None
        assert decision.preference_score >= 0.55


@pytest.mark.asyncio
async def test_agent_affinity_skips_rediscovery_on_next_resolve(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """Once an agent settled on strong, the next run starts there — no cheap retry."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, _balanced, strong = await _seed_tiers(db, tenant)
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Sticky",
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()

        store_agent_affinity(agent, tier="strong", config_id=strong.id)
        assert agent_affinity(agent)["tier"] == "strong"

        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=agent.id,
            agent=agent,
            run=None,
            messages=[NeutralMessage(role="user", content="hi")],
        )
        assert concrete.id == strong.id
        assert decision.reason == "agent_affinity"
        assert decision.signals.get("agent_affinity") == "strong"

        # Affinity never downgrades from a weaker success.
        remember_agent_route(agent, auto, run=None, concrete=fast)
        assert agent_affinity(agent)["tier"] == "strong"


def _copilot_request(turn: str) -> tuple[list[NeutralMessage], list[NeutralTool]]:
    """A chat request as the Copilot sends it: a ~40 000-char system prompt, a
    long history, the turn, a harness reminder after it (role=user as well)
    and 42 offered tools."""
    messages = [NeutralMessage(role="system", content="You are the Copilot. " + "s" * 40_000)]
    for i in range(15):
        messages.append(NeutralMessage(role="user", content=f"Analyse and compare item {i}"))
        messages.append(NeutralMessage(role="assistant", content="Done. " + "a" * 500))
    messages.append(NeutralMessage(role="user", content=turn))
    messages.append(
        NeutralMessage(
            role="user",
            content="<system-reminder>Evaluate the ledger step by step.</system-reminder>",
        )
    )
    tools = [
        NeutralTool(name=f"tool_{i}", description="d" * 800, parameters={"type": "object"})
        for i in range(42)
    ]
    return messages, tools


@pytest.mark.asyncio
async def test_a_short_chat_turn_is_fast_whatever_the_request_around_it(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """The system prompt, the history, a harness reminder and the offered
    tools are the same for every turn: they say nothing about this one."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    turn = "Wie viel Budget ist noch übrig?"
    messages, tools = _copilot_request(turn)
    async with app_session(tenant) as db:
        auto, fast, _balanced, _strong = await _seed_tiers(db, tenant)
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            run=None,
            messages=messages,
            tools=tools,
            turn_text=turn,
        )
        assert concrete.id == fast.id
        assert decision.reason == "complexity=fast"
        assert decision.signals["judged"] == "turn"
        assert decision.signals["turn_chars"] == len(turn)
        assert decision.signals["has_code"] is False
        assert decision.signals["keyword_hit"] is False
        assert decision.signals["needs_vision"] is False
        assert decision.signals["n_tools"] == 42


@pytest.mark.asyncio
async def test_the_turn_decides_the_tier_and_the_signals_say_why(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, balanced, strong = await _seed_tiers(db, tenant)

        turn = "Analysiere die Umsätze und vergleiche sie mit dem Vorjahr"
        messages, tools = _copilot_request(turn)
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, messages=messages, tools=tools,
            turn_text=turn,
        )  # fmt: skip
        assert concrete.id == balanced.id
        assert decision.signals["keyword_hit"] is True

        pasted = "Was steht hier drin?\n" + ("Zeile eines Dokuments. " * 700)
        messages, tools = _copilot_request(pasted)
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, messages=messages, tools=tools,
            turn_text=pasted,
        )  # fmt: skip
        assert concrete.id == strong.id
        assert decision.signals["turn_chars"] == len(pasted)

        # An image needs a tier that can see; only strong can here.
        messages, tools = _copilot_request("Was ist das?")
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, messages=messages, tools=tools,
            turn_text="Was ist das?", needs_vision=True,
        )  # fmt: skip
        assert concrete.id == strong.id
        assert decision.signals["desired"] == "balanced"
        assert decision.signals["needs_vision"] is True


@pytest.mark.asyncio
async def test_without_a_turn_text_the_last_user_message_is_judged(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """A caller with no turn of its own (a one-off completion) still routes."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, balanced, _strong = await _seed_tiers(db, tenant)
        concrete, decision = await resolve_auto_config(
            db,
            auto,
            tenant_id=tenant,
            agent_id=None,
            messages=[
                NeutralMessage(role="system", content="s" * 40_000),
                NeutralMessage(role="user", content="Compare the two plans"),
            ],
        )
        assert concrete.id == balanced.id
        assert decision.signals["judged"] == "last_user_message"


@pytest.mark.asyncio
async def test_the_context_window_check_still_measures_the_whole_request(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """A short turn does not make a 10 000-token request fit a small model."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    turn = "What time is it?"
    messages, tools = _copilot_request(turn)
    async with app_session(tenant) as db:
        auto, fast, balanced, _strong = await _seed_tiers(db, tenant)
        fast.params = {"context_window": 4_000}
        await db.flush()
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, messages=messages, tools=tools,
            turn_text=turn,
        )  # fmt: skip
        assert concrete.id == balanced.id
        assert decision.signals["desired"] == "fast"


@pytest.mark.asyncio
async def test_an_escalation_still_bumps_a_turn_judged_fast(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    turn = "What time is it?"
    messages, tools = _copilot_request(turn)
    async with app_session(tenant) as db:
        auto, fast, balanced, _strong = await _seed_tiers(db, tenant)
        run = _FakeRun()
        concrete, _decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, run=run,  # type: ignore[arg-type]
            messages=messages, tools=tools, turn_text=turn,
        )  # fmt: skip
        assert concrete.id == fast.id
        bumped = await escalate_auto_router(
            db, auto, tenant_id=tenant, agent_id=None, run=run,  # type: ignore[arg-type]
            reason="empty_tool_result", messages=messages, tools=tools, turn_text=turn,
        )  # fmt: skip
        assert bumped is not None and bumped[0].id == balanced.id
        # The latch holds on the next step of the same run.
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, run=run,  # type: ignore[arg-type]
            messages=messages, tools=tools, turn_text=turn,
        )  # fmt: skip
        assert concrete.id == balanced.id
        assert decision.reason == "escalation_latch"


def test_preference_score_judges_the_given_text_not_the_request() -> None:
    examples = [
        {"text": "security compliance legal audit", "needs_strong": True},
        {"text": "hello world greeting", "needs_strong": False},
    ]
    request = [
        NeutralMessage(role="system", content="security compliance legal audit rules"),
        NeutralMessage(role="user", content="hello world greeting"),
    ]
    score = preference_score(messages=request, examples=examples, text="hello world greeting")
    assert score == 0.0


def test_a_preference_label_is_taken_from_the_turn_when_given() -> None:
    auto = m.ModelConfig(
        tenant_id=uuid.uuid4(),
        provider=AUTO_PROVIDER,
        model=AUTO_MODEL,
        locality="cloud",
        params={"preference_router": True, "tiers": {"fast": str(uuid.uuid4())}},
    )
    turn = "Please migrate the billing schema carefully and verify constraints"
    messages = [
        NeutralMessage(role="user", content=turn),
        NeutralMessage(
            role="user", content="<system-reminder>You repeated a call.</system-reminder>"
        ),
    ]
    assert record_preference_label(
        auto, messages=messages, needs_strong=True, source="cascade:self_check", turn_text=turn
    )
    assert auto.params["preference_learned"][0]["text"] == turn


async def _agent_row(db: Any, tenant: uuid.UUID, definition: dict[str, Any]) -> m.Agent:
    dept = m.Department(tenant_id=tenant, name="Ops", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Sticky",
        definition=definition,
        presentation={},
    )
    db.add(agent)
    await db.flush()
    return agent


@pytest.mark.asyncio
async def test_a_chat_turn_is_judged_on_its_own_whatever_the_agent_remembers(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """Affinity only ever rises, so one hard turn would put every later chat
    turn of the agent on the strong tier for good."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, balanced, strong = await _seed_tiers(db, tenant)
        agent = await _agent_row(db, tenant, {})
        store_agent_affinity(agent, tier="strong", config_id=strong.id)
        run = _FakeRun()

        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=agent.id, agent=agent, run=run,  # type: ignore[arg-type]
            messages=[], turn_text="Wie viel Budget ist noch übrig?", use_affinity=False,
        )  # fmt: skip
        assert concrete.id == fast.id
        assert decision.signals["agent_affinity"] == "strong"
        assert decision.signals["affinity"] == "skipped_chat_turn"
        assert "affinity" in decision.reason and "chat" in decision.reason

        # Escalation within the run still works, and teaches the agent nothing.
        bumped = await escalate_auto_router(
            db, auto, tenant_id=tenant, agent_id=agent.id, agent=agent, run=run,  # type: ignore[arg-type]
            reason="tool_error", messages=[], turn_text="x", use_affinity=False,
        )  # fmt: skip
        assert bumped is not None and bumped[0].id == balanced.id

        fresh = await _agent_row(db, tenant, {})
        bumped = await escalate_auto_router(
            db, auto, tenant_id=tenant, agent_id=fresh.id, agent=fresh, run=_FakeRun(),  # type: ignore[arg-type]
            reason="tool_error", messages=[], turn_text="x", use_affinity=False,
        )  # fmt: skip
        assert bumped is not None
        assert agent_affinity(fresh) == {}
        remember_agent_route(fresh, auto, run=None, concrete=strong, use_affinity=False)
        assert agent_affinity(fresh) == {}


@pytest.mark.asyncio
async def test_an_affinity_learned_under_the_old_estimate_is_ignored(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    """The old estimate put every run with tools on strong, so every agent on
    Auto has `strong` stored. Only an affinity written since counts."""
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, fast, _balanced, strong = await _seed_tiers(db, tenant)
        old = {"tier": "strong", "config_id": str(strong.id)}
        agent = await _agent_row(db, tenant, {"auto_router_affinity": old})
        assert agent_affinity(agent) == {}

        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=agent.id, agent=agent,
            messages=[], turn_text="go",
        )  # fmt: skip
        assert concrete.id == fast.id
        assert decision.signals["affinity"] == "ignored_old_format"
        assert "affinity" in decision.reason

        # A weaker tier may replace the old value: it was never a real finding.
        store_agent_affinity(agent, tier="fast", config_id=fast.id)
        assert agent_affinity(agent) == {"tier": "fast", "config_id": str(fast.id), "v": 2}


@pytest.mark.asyncio
async def test_an_agent_run_still_starts_on_the_tier_it_learned(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, _balanced, strong = await _seed_tiers(db, tenant)
        agent = await _agent_row(db, tenant, {})
        store_agent_affinity(agent, tier="strong", config_id=strong.id)
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=agent.id, agent=agent,
            messages=[], turn_text="go",
        )  # fmt: skip
        assert concrete.id == strong.id
        assert decision.reason == "agent_affinity"
        assert decision.signals["affinity"] == "applied"


def test_files_attached_to_the_turn_count_towards_its_length() -> None:
    """A long document is a long input, pasted or attached. Only its size is
    judged: what it says is not the person's request."""
    assert estimate_complexity(turn_text="", attached_chars=15_000) == ComplexityTier.STRONG
    assert estimate_complexity(turn_text="Fasse zusammen", attached_chars=5_000) == (
        ComplexityTier.BALANCED
    )
    assert estimate_complexity(turn_text="Was steht da?", attached_chars=300) == (
        ComplexityTier.FAST
    )
    signals = turn_signals("Was steht da?", attached_chars=5_000)
    assert signals["turn_chars"] == len("Was steht da?")
    assert signals["attached_chars"] == 5_000


@pytest.mark.asyncio
async def test_the_decision_log_says_how_much_was_attached(
    app_session: AppSessionFactory, platform_llm_keys: None
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    async with app_session(tenant) as db:
        auto, _fast, _balanced, strong = await _seed_tiers(db, tenant)
        concrete, decision = await resolve_auto_config(
            db, auto, tenant_id=tenant, agent_id=None, messages=[],
            turn_text="", attached_chars=20_000,
        )  # fmt: skip
        assert concrete.id == strong.id
        assert decision.signals["attached_chars"] == 20_000
        assert decision.signals["turn_chars"] == 0


@pytest.mark.asyncio
async def test_the_strongest_connected_tier_skips_an_unconnected_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_llm_keys: None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        auto, _fast, balanced, strong = await _seed_tiers(db, tenant)
        assert (await strongest_connected_tier(db, auto, tenant_id=tenant)) is strong
        monkeypatch.setattr(config.get_settings(), "anthropic_api_key", "", raising=False)
        assert (await strongest_connected_tier(db, auto, tenant_id=tenant)) is balanced
