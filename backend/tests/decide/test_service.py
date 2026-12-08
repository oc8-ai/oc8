"""`decide()`: the decision model first, the LLM for what it is not sure of,
one audit event and the metering for every call."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.config import get_settings
from oc8.decide import decide, service
from oc8.decide.llm import LlmOutcome
from oc8.decide.types import Answer, DecisionRequest, DecisionResult, Question
from oc8.modelrouter.router import ModelRouter
from oc8.modelrouter.types import Usage
from tests.conftest import AppSessionFactory

CONTEXT = "SECRET-CONTEXT: the customer at Acme says the server is down."
QUESTIONS = {
    "q1": Question(kind="yes_no", instructions="INSTR-ONE is the message urgent?"),
    "q2": Question(
        kind="choice", instructions="INSTR-TWO which team?", options=("OPT-sales", "OPT-support")
    ),
}


def _yes(p: float, path: str = "decision") -> Answer:
    return Answer(p >= 0.5, max(p, 1 - p), {"yes": p, "no": 1 - p}, path)  # type: ignore[arg-type]


def _choice(value: str, confidence: float, path: str = "decision") -> Answer:
    return Answer(value, confidence, None, path)  # type: ignore[arg-type]


@dataclass
class _FakeAdapter:
    answers: dict[str, Answer | None]
    tokens_in: int = 77
    delay: float = 0.0
    calls: list[DecisionRequest] = field(default_factory=list)
    provider: str = "typesafe"
    #: Set once the dispatch has begun, for a test that cancels during it.
    dispatching: asyncio.Event = field(default_factory=asyncio.Event)

    async def decide(self, req: DecisionRequest) -> DecisionResult:
        self.calls.append(req)
        self.dispatching.set()
        if self.delay:
            await asyncio.sleep(self.delay)
        return DecisionResult(
            answers={qid: self.answers.get(qid) for qid in req.questions},
            provider="typesafe",
            model=req.model,
            tokens_in=self.tokens_in,
        )


@dataclass
class _FakeLlm:
    answers: dict[str, Answer | None]
    delay: float = 0.0
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def __call__(self, db: Any, **kwargs: Any) -> LlmOutcome:
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        return LlmOutcome(
            answers={qid: self.answers.get(qid) for qid in kwargs["questions"]},
            usage=Usage(tokens_in=300, tokens_out=20, cache_read_tokens=5),
            provider="ollama",
            model="mistral:latest",
        )


@pytest.fixture
def usage_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def record(db: Any, **kwargs: Any) -> None:
        rows.append(kwargs)

    monkeypatch.setattr(service, "record_usage", record)
    return rows


def _install(
    monkeypatch: pytest.MonkeyPatch, adapter: _FakeAdapter | None, llm: _FakeLlm
) -> list[tuple[str, str | None]]:
    built: list[tuple[str, str | None]] = []

    def build(name: str, settings: Any, base_url: str | None = None, api_key: str | None = None):
        built.append((name, base_url))
        if adapter is None:
            raise AssertionError("the decision adapter must not be built")
        return adapter

    monkeypatch.setattr(service, "build_decision_adapter", build)
    monkeypatch.setattr(service, "answer_with_llm", llm)
    return built


async def _tenant(
    app_session: AppSessionFactory,
    *,
    decision: dict[str, Any] | None = None,
    thresholds: dict[str, float] | None = None,
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """A fresh tenant, optionally with a decision model picked."""
    tenant = uuid.uuid4()
    model_id: uuid.UUID | None = None
    async with app_session(tenant) as db:
        settings: dict[str, Any] = {}
        org = m.Organization(
            id=tenant, slug=f"test-{tenant.hex[:12]}", name="Test", tier="standard", region="eu"
        )
        db.add(org)
        await db.flush()
        if decision is not None:
            cfg = m.ModelConfig(
                tenant_id=tenant,
                provider=decision.get("provider", "typesafe"),
                model=decision.get("model", "jev-latest"),
                locality=decision.get("locality", "cloud"),
                params={"capability": "decision"},
                chat_enabled=False,
            )
            db.add(cfg)
            await db.flush()
            model_id = cfg.id
            settings["decision_model_id"] = str(cfg.id)
        if thresholds is not None:
            settings["decision_thresholds"] = thresholds
        org.settings = settings
    return tenant, model_id


async def _model(
    app_session: AppSessionFactory, tenant: uuid.UUID, provider: str, model: str, locality: str
) -> m.ModelConfig:
    async with app_session(tenant) as db:
        cfg = m.ModelConfig(tenant_id=tenant, provider=provider, model=model, locality=locality)
        db.add(cfg)
        await db.flush()
    return cfg


async def _audits(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.AuditEvent]:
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


async def test_decide_uses_decision_model_and_skips_llm_when_confident(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-support", 0.9)})
    llm = _FakeLlm({})
    _install(monkeypatch, adapter, llm)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )

    assert answers["q1"] is not None and answers["q1"].value is True
    assert answers["q2"] is not None and answers["q2"].value == "OPT-support"
    assert {a.path for a in answers.values() if a} == {"decision"}
    assert len(adapter.calls) == 1 and llm.calls == []
    [audit] = await _audits(app_session, tenant)
    assert audit.action == "trigger.precondition" and audit.decision == "answered"
    assert audit.resource["cascaded"] == []
    assert audit.resource["provider"] == "typesafe"


async def test_decide_cascades_only_low_confidence_ids(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.95), "q2": _choice("OPT-sales", 0.6)})
    llm = _FakeLlm({"q2": _choice("OPT-support", 0.85, "llm")})
    _install(monkeypatch, adapter, llm)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )

    assert answers["q1"] is not None and answers["q1"].path == "decision"
    assert answers["q2"] is not None
    assert (answers["q2"].value, answers["q2"].path) == ("OPT-support", "llm")
    [call] = llm.calls
    assert set(call["questions"]) == {"q2"}
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["cascaded"] == ["q2"]
    assert audit.resource["answers"]["q2"]["path"] == "llm"
    assert audit.resource["answers"]["q1"]["path"] == "decision"


async def test_decide_keeps_the_low_confidence_answer_when_the_llm_has_none(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.95), "q2": _choice("OPT-sales", 0.6)})
    _install(monkeypatch, adapter, _FakeLlm({}))
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert answers["q2"] is not None and answers["q2"].confidence == pytest.approx(0.6)


async def test_decide_threshold_per_purpose_from_settings(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(
        app_session, decision={}, thresholds={"trigger.precondition": 0.95, "router.x": 2.0}
    )
    adapter = _FakeAdapter({"q1": _yes(0.9), "q2": _choice("OPT-sales", 0.9)})
    llm = _FakeLlm({})
    _install(monkeypatch, adapter, llm)

    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
        # 0.9 clears the default 0.8 for another purpose ...
        await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
        )
        # ... and for one whose stored threshold is out of range.
        await decide(db, tenant_id=tenant, purpose="router.x", context=CONTEXT, questions=QUESTIONS)

    assert len(llm.calls) == 1
    assert set(llm.calls[0]["questions"]) == {"q1", "q2"}


async def test_decide_without_decision_model_and_no_llm_fallback_calls_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session)
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    built = _install(monkeypatch, None, llm)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
        )

    assert answers == {"q1": None, "q2": None}
    assert built == [] and llm.calls == [] and usage_rows == []
    [audit] = await _audits(app_session, tenant)
    assert audit.decision == "no_answer"


async def test_decide_without_decision_model_asks_the_llm(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session)
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    _install(monkeypatch, None, llm)
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert answers["q1"] is not None and answers["q1"].path == "llm"
    assert answers["q2"] is None
    assert set(llm.calls[0]["questions"]) == {"q1", "q2"}


async def test_decide_stale_decision_model_counts_as_none(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, model_id = await _tenant(app_session, decision={})
    async with app_session(tenant) as db:
        cfg = await db.get(m.ModelConfig, model_id)
        assert cfg is not None
        cfg.params = {}  # no longer a decision model
    built = _install(monkeypatch, None, _FakeLlm({}))
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
        )
    assert answers == {"q1": None, "q2": None} and built == []


async def test_restricted_context_never_reaches_cloud_decision_model(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={"locality": "cloud"})
    local = await _model(app_session, tenant, "ollama", "llama3.1:8b", "local")
    cloud = await _model(app_session, tenant, "openai", "gpt-4o", "cloud")
    adapter = _FakeAdapter({"q1": _yes(0.99)})
    llm = _FakeLlm({"q1": _yes(0.9, "llm"), "q2": _choice("OPT-sales", 0.9, "llm")})
    _install(monkeypatch, adapter, llm)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
            model_config=local,
            contains_restricted=True,
        )
    assert adapter.calls == []
    [call] = llm.calls
    assert call["contains_restricted"] is True
    assert call["model_config"].id == local.id
    assert answers["q1"] is not None and answers["q1"].path == "llm"

    # No local model and a cloud default: nothing is asked, every answer is None.
    monkeypatch.setattr(get_settings(), "default_model_provider", "openai")
    llm.calls.clear()
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
            model_config=cloud,
            contains_restricted=True,
        )
    assert answers == {"q1": None, "q2": None}
    assert adapter.calls == [] and llm.calls == []


async def test_decide_total_timeout_returns_none(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    assert service.TOTAL_TIMEOUT_S == 20.0
    monkeypatch.setattr(service, "TOTAL_TIMEOUT_S", 0.3)
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.6)})
    llm = _FakeLlm({"q1": _yes(0.99, "llm")}, delay=30)
    _install(monkeypatch, adapter, llm)

    started = time.monotonic()
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert time.monotonic() - started < 5
    # q1 keeps the decision model's own answer; q2 had none.
    assert answers["q1"] is not None and answers["q1"].path == "decision"
    assert answers["q2"] is None
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["timed_out"] is True


async def test_decide_audits_without_context(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-support", 0.5)})
    _install(monkeypatch, adapter, _FakeLlm({"q2": _choice("OPT-sales", 0.9, "llm")}))
    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    [audit] = await _audits(app_session, tenant)
    dumped = json.dumps(audit.resource)
    assert "SECRET-CONTEXT" not in dumped
    assert "INSTR-" not in dumped
    assert "OPT-support" not in dumped  # an option nobody chose
    res = audit.resource
    assert res["purpose"] == "trigger.precondition"
    assert res["questions"] == {"q1": "yes_no", "q2": "choice"}
    assert res["answers"]["q2"] == {"value": "OPT-sales", "confidence": 0.9, "path": "llm"}
    assert res["context_truncated"] is False
    assert (res["llm_provider"], res["llm_model"]) == ("ollama", "mistral:latest")


async def test_decide_trims_context_to_the_provider_cap_and_cascades(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(
        app_session, decision={"provider": "decision_compatible", "model": "laya-auto"}
    )
    monkeypatch.setattr(
        service,
        "decision_base_url",
        _const("https://laya.example.com"),  # skip the credential lookup
    )
    monkeypatch.setattr(ModelRouter, "guard_decision", lambda self, req, resolver=None: req)
    adapter = _FakeAdapter({"q1": _yes(0.99), "q2": _choice("OPT-sales", 0.99)})
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    _install(monkeypatch, adapter, llm)
    context = "A" * 3000 + "MIDDLE" + "Z" * 40000

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=context,
            questions=QUESTIONS,
        )
    [req] = adapter.calls
    assert len(req.context) <= 2000
    assert req.context.startswith("A") and req.context.endswith("Z")
    assert "characters omitted" in req.context
    # A cut context is never trusted: every id goes to the LLM, with the 32k cap.
    [call] = llm.calls
    assert set(call["questions"]) == {"q1", "q2"}
    assert len(call["context"]) <= 32_000
    assert answers["q1"] is not None and answers["q1"].path == "llm"
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["context_truncated"] is True


def _const(value: Any) -> Any:
    async def f(*_a: Any, **_k: Any) -> Any:
        return value

    return f


async def test_decide_meters_decision_tokens_out_zero(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.5)}, tokens_in=77)
    _install(monkeypatch, adapter, _FakeLlm({"q2": _choice("OPT-sales", 0.9, "llm")}))
    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    decision_row, llm_row = usage_rows
    assert decision_row["provider"] == "typesafe" and decision_row["model"] == "jev-latest"
    assert (decision_row["tokens_in"], decision_row["tokens_out"]) == (77, 0)
    assert llm_row["provider"] == "ollama" and llm_row["model"] == "mistral:latest"
    assert (llm_row["tokens_in"], llm_row["tokens_out"]) == (300, 20)
    assert llm_row["cache_read_tokens"] == 5
    assert decision_row["request_id"] != llm_row["request_id"]


async def test_decide_metering_failure_never_fails_decide(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("meter down")

    monkeypatch.setattr(service, "record_usage", broken)
    tenant, _ = await _tenant(app_session, decision={})
    _install(
        monkeypatch, _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.9)}), _FakeLlm({})
    )
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert answers["q1"] is not None
    assert len(await _audits(app_session, tenant)) == 1


async def test_decide_provider_error_goes_to_llm_without_retry(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    from oc8.decide.types import DecisionUnavailable

    class _Down(_FakeAdapter):
        async def decide(self, req: DecisionRequest) -> DecisionResult:
            self.calls.append(req)
            raise DecisionUnavailable("down")

    tenant, _ = await _tenant(app_session, decision={})
    adapter = _Down({})
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    _install(monkeypatch, adapter, llm)
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert len(adapter.calls) == 1
    assert answers["q1"] is not None and answers["q1"].path == "llm"
    assert [r["provider"] for r in usage_rows] == ["ollama"]


async def test_decide_guards_every_dispatch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    seen: list[DecisionRequest] = []
    original = ModelRouter.guard_decision

    def spy(self: Any, req: DecisionRequest, resolver: Any = None) -> DecisionRequest:
        seen.append(req)
        return original(self, req, resolver=resolver)

    monkeypatch.setattr(ModelRouter, "guard_decision", spy)
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.9)})
    _install(monkeypatch, adapter, _FakeLlm({}))
    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert len(seen) == 1
    # The adapter got the guarded request (canonical provider), not the raw one.
    assert adapter.calls[0].provider == "typesafe"


@pytest.mark.parametrize("purpose", ["", "trigger", "Trigger.precondition", "a.b-c", "x."])
async def test_decide_refuses_a_bad_purpose(app_session: AppSessionFactory, purpose: str) -> None:
    async with app_session(uuid.uuid4()) as db:
        with pytest.raises(ValueError):
            await decide(
                db, tenant_id=uuid.uuid4(), purpose=purpose, context="x", questions=QUESTIONS
            )


async def test_decide_refuses_invalid_questions(app_session: AppSessionFactory) -> None:
    async with app_session(uuid.uuid4()) as db:
        with pytest.raises(ValueError):
            await decide(
                db,
                tenant_id=uuid.uuid4(),
                purpose="trigger.precondition",
                context="x",
                questions={},
            )


# ---------------------------------------------------------------- fix round


async def test_decide_timeout_during_a_db_bound_llm_call_keeps_the_callers_session(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """The deadline fires while the LLM path is inside a database statement.
    The caller's session must still run a query and commit."""
    monkeypatch.setattr(service, "TOTAL_TIMEOUT_S", 0.5)
    tenant, _ = await _tenant(app_session)
    seen: list[Any] = []

    async def slow_llm(db: Any, **kwargs: Any) -> LlmOutcome:
        seen.append(db)
        await db.execute(text("SELECT pg_sleep(30)"))
        raise AssertionError("not reached")

    _install(monkeypatch, None, _FakeLlm({}))
    monkeypatch.setattr(service, "answer_with_llm", slow_llm)

    started = time.monotonic()
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
        assert answers == {"q1": None, "q2": None}
        assert seen and seen[0] is not db
        assert (await db.execute(select(m.Organization.id))).first() is not None
    assert time.monotonic() - started < 10
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["timed_out"] is True


async def test_decide_db_error_leaves_the_callers_transaction_usable(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})

    async def broken_key(db: Any, **_k: Any) -> str:
        await db.execute(text("SELECT * FROM no_such_table_for_decide"))
        raise AssertionError("not reached")

    monkeypatch.setattr(service, "resolve_model_key", broken_key)
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    _install(monkeypatch, _FakeAdapter({}), llm)
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
        assert (await db.execute(select(m.Organization.id))).first() is not None
    assert answers["q1"] is not None and answers["q1"].path == "llm"
    assert len(await _audits(app_session, tenant)) == 1


async def test_decide_without_llm_fallback_drops_answers_from_a_cut_context(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(
        app_session, decision={"provider": "decision_compatible", "model": "laya-auto"}
    )
    monkeypatch.setattr(service, "decision_base_url", _const("https://laya.example.com"))
    monkeypatch.setattr(ModelRouter, "guard_decision", lambda self, req, resolver=None: req)
    adapter = _FakeAdapter({"q1": _yes(0.99), "q2": _choice("OPT-sales", 0.99)})
    _install(monkeypatch, adapter, _FakeLlm({}))
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context="x" * 5000,
            questions=QUESTIONS,
            llm_fallback=False,
        )
    assert len(adapter.calls) == 1
    assert answers == {"q1": None, "q2": None}


async def test_restricted_through_the_real_router_uses_the_agents_local_fallback(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """A cloud decision model, restricted content and an agent pinned to a
    cloud model whose fallback is local: the real `fallback_model` and the
    real router send it to the local model only."""
    from oc8.decide import llm as llm_module
    from oc8.modelrouter.types import CompletionResult, ToolCall

    tenant, _ = await _tenant(app_session, decision={"locality": "cloud"})
    local = await _model(app_session, tenant, "ollama", "qwen-small", "local")
    async with app_session(tenant) as db:
        cloud = m.ModelConfig(
            tenant_id=tenant,
            provider="openai",
            model="gpt-4o",
            locality="cloud",
            fallbacks=[str(local.id)],
        )
        db.add(cloud)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="Responder")
        db.add(agent)
        await db.flush()

    async def fake_resolve_version(_db: Any, run: Any, _agent: Any) -> dict[str, Any]:
        return {"model_config_id": str(cloud.id)}

    monkeypatch.setattr(llm_module, "resolve_version", fake_resolve_version)

    def no_decision_adapter(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("restricted content reached the cloud decision model")

    monkeypatch.setattr(service, "build_decision_adapter", no_decision_adapter)

    class _Ollama:
        provider = "ollama"

        def __init__(self) -> None:
            self.calls: list[Any] = []

        async def complete(self, req: Any) -> CompletionResult:
            self.calls.append(req)
            return CompletionResult(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="submit_decisions",
                        arguments={
                            "q1": {"probability": 0.9},
                            "q2": {"choice": "OPT-sales", "confidence": 0.9},
                        },
                    )
                ],
                usage=Usage(tokens_in=10, tokens_out=5),
                stop_reason="tool_use",
                provider="ollama",
                model=req.model,
            )

    ollama = _Ollama()
    built: list[str] = []
    real = ModelRouter(get_settings())

    def adapter(canonical: str, *, base_url: Any = None, api_key: Any = None) -> Any:
        built.append(canonical)
        if canonical != "ollama":
            raise AssertionError(f"restricted content reached {canonical}")
        return ollama

    monkeypatch.setattr(real, "_adapter", adapter)
    monkeypatch.setattr(llm_module, "get_model_router", lambda: real)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
            agent=agent,
            contains_restricted=True,
        )
    assert built == ["ollama"]
    assert [c.model for c in ollama.calls] == ["qwen-small"]
    assert answers["q1"] is not None and answers["q1"].path == "llm"
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["decision_refused"] == "restricted"


async def test_decide_lets_cancellation_through(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.99)}, delay=30)
    _install(monkeypatch, adapter, _FakeLlm({}))
    async with app_session(tenant) as db:
        task = asyncio.create_task(
            decide(
                db,
                tenant_id=tenant,
                purpose="trigger.precondition",
                context=CONTEXT,
                questions=QUESTIONS,
            )
        )
        # Cancelled once the dispatch is under way, never before.
        await asyncio.wait_for(adapter.dispatching.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_within_retrieves_an_orphaned_tasks_exception() -> None:
    """A task cut off by the deadline that raises while cleaning up, after
    its grace period, never leaves "Task exception was never retrieved"."""
    import gc

    loop = asyncio.get_running_loop()
    unretrieved: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _l, ctx: unretrieved.append(ctx))
    cleaned = asyncio.Event()

    async def slow_then_broken_cleanup() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # longer than the grace period
            cleaned.set()
            raise RuntimeError("cleanup failed") from None

    original = service._CLEANUP_S
    service._CLEANUP_S = 0.05  # type: ignore[misc]
    try:
        with pytest.raises(TimeoutError):
            await service._within(loop.time() + 0.05, slow_then_broken_cleanup())
        await asyncio.wait_for(cleaned.wait(), 2)
        await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        service._CLEANUP_S = original  # type: ignore[misc]
        loop.set_exception_handler(previous)
    assert not [c for c in unretrieved if "never retrieved" in str(c.get("message"))]


# --- final review fixes --------------------------------------------------------------


class _BrokenLlm(_FakeLlm):
    async def __call__(self, db: Any, **kwargs: Any) -> LlmOutcome:
        self.calls.append(kwargs)
        raise RuntimeError("llm down")


async def test_a_cut_context_never_comes_back_confident_when_the_llm_fails(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """The decision model read the context cut to its cap and is sure; the
    LLM, which would read it whole, fails: no confident answer comes back."""
    tenant, _ = await _tenant(
        app_session, decision={"provider": "decision_compatible", "model": "laya-auto"}
    )
    monkeypatch.setattr(service, "decision_base_url", _const("https://laya.example.com"))
    monkeypatch.setattr(ModelRouter, "guard_decision", lambda self, req, resolver=None: req)
    adapter = _FakeAdapter({"q1": _yes(0.99), "q2": _choice("OPT-sales", 0.99)})
    llm = _BrokenLlm({})
    _install(monkeypatch, adapter, llm)

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context="x" * 5000,
            questions=QUESTIONS,
        )
    assert len(adapter.calls) == 1 and len(llm.calls) == 1
    for answer in answers.values():
        assert answer is None or answer.confidence < service.DEFAULT_THRESHOLD
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["context_truncated"] is True


async def test_the_audit_carries_the_callers_subject(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    _install(
        monkeypatch, _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.9)}), _FakeLlm({})
    )
    trigger_id = str(uuid.uuid4())

    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
            subject={"trigger_id": trigger_id, "event_key": "evt:src:1"},
        )
        await decide(
            db, tenant_id=tenant, purpose="router.complexity", context=CONTEXT, questions=QUESTIONS
        )
    by_purpose = {a.action: a for a in await _audits(app_session, tenant)}
    assert by_purpose["trigger.precondition"].resource["subject"] == {
        "trigger_id": trigger_id,
        "event_key": "evt:src:1",
    }
    assert "subject" not in by_purpose["router.complexity"].resource


async def test_nothing_counts_as_cascaded_when_the_llm_never_runs(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """The decision model timed out, so the LLM is never asked: nothing was
    re-asked, and the audit says so."""
    monkeypatch.setattr(service, "TOTAL_TIMEOUT_S", 0.2)
    tenant, _ = await _tenant(app_session, decision={})
    llm = _FakeLlm({"q1": _yes(0.9, "llm")})
    _install(monkeypatch, _FakeAdapter({"q1": _yes(0.99)}, delay=5), llm)

    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    assert llm.calls == []
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["timed_out"] is True
    assert audit.resource["cascaded"] == []


async def test_an_unapproved_local_decision_model_audits_not_local(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """A model marked local whose endpoint the operator has not approved is
    refused as not local -- not as restricted content, which it never saw."""
    monkeypatch.setattr(get_settings(), "decision_local_endpoints", "")
    tenant, _ = await _tenant(
        app_session,
        decision={"provider": "decision_compatible", "model": "laya-auto", "locality": "local"},
    )
    monkeypatch.setattr(service, "decision_base_url", _const("http://10.0.0.5:8080"))
    _install(monkeypatch, None, _FakeLlm({"q1": _yes(0.9, "llm")}))

    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["decision_refused"] == "not_local"


async def test_a_network_timeout_bounds_the_dispatch_and_keeps_the_callers_session(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """`network_timeout_s` cuts off a slow decision model; the caller's
    session runs a query and commits after it, the audit says it timed out,
    and the cut-off call is not metered (a documented gap)."""
    tenant, _ = await _tenant(app_session, decision={})
    _install(monkeypatch, _FakeAdapter({"q1": _yes(0.99)}, delay=30), _FakeLlm({}))

    started = time.monotonic()
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
            network_timeout_s=0.2,
        )
        assert answers == {"q1": None, "q2": None}
        assert (await db.execute(select(m.Organization.id))).first() is not None
        await db.commit()
    assert time.monotonic() - started < 5
    assert usage_rows == []
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["timed_out"] is True


async def test_a_network_timeout_never_counts_the_database_work(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    """Planning before the dispatch, and metering and audit after it, run
    outside the deadline: slow database work never turns into no answer."""
    tenant, _ = await _tenant(app_session, decision={})

    async def slow_key(db: Any, **_k: Any) -> str:
        await db.execute(text("SELECT pg_sleep(0.5)"))
        return "sk-test"

    monkeypatch.setattr(service, "resolve_model_key", slow_key)
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.9)}, delay=0.05)
    _install(monkeypatch, adapter, _FakeLlm({}))

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
            network_timeout_s=0.3,
        )
    assert answers["q1"] is not None and answers["q1"].path == "decision"
    [row] = usage_rows
    assert row["provider"] == "typesafe" and row["tokens_in"] == 77
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["timed_out"] is False


async def test_a_cancellation_during_the_dispatch_keeps_the_callers_session(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.99)}, delay=30)
    _install(monkeypatch, adapter, _FakeLlm({}))
    async with app_session(tenant) as db:
        task = asyncio.create_task(
            decide(
                db,
                tenant_id=tenant,
                purpose="router.complexity",
                context=CONTEXT,
                questions=QUESTIONS,
                llm_fallback=False,
                network_timeout_s=10,
            )
        )
        # Cancelled once the dispatch is under way, never before.
        await asyncio.wait_for(adapter.dispatching.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await db.execute(select(m.Organization.id))).first() is not None
        await db.commit()


@pytest.mark.parametrize("bad", [0, -1.0, float("nan")])
async def test_decide_refuses_an_invalid_network_timeout(
    app_session: AppSessionFactory, bad: float
) -> None:
    tenant, _ = await _tenant(app_session)
    async with app_session(tenant) as db:
        with pytest.raises(ValueError):
            await decide(
                db,
                tenant_id=tenant,
                purpose="router.complexity",
                context=CONTEXT,
                questions=QUESTIONS,
                network_timeout_s=bad,
            )


async def test_a_caller_that_rolls_back_keeps_the_usage_and_the_audit(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider was called whatever becomes of the caller's transaction:
    the usage row and the audit event are committed in a session of their
    own, so a turn that fails and rolls back after `decide()` keeps them."""
    from oc8.models.ops import TokenUsageRecord

    tenant, _ = await _tenant(app_session, decision={})
    adapter = _FakeAdapter({"q1": _yes(0.97), "q2": _choice("OPT-sales", 0.9)}, tokens_in=41)
    _install(monkeypatch, adapter, _FakeLlm({}))

    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
            network_timeout_s=5,
        )
        assert answers["q1"] is not None
        await db.rollback()

    [audit] = await _audits(app_session, tenant)
    assert audit.action == "router.complexity" and audit.decision == "answered"
    async with app_session(tenant) as db:
        [row] = (
            await db.scalars(select(TokenUsageRecord).where(TokenUsageRecord.tenant_id == tenant))
        ).all()
    assert (row.provider, row.tokens_in) == ("typesafe", 41)


async def test_an_llm_answer_without_the_tool_call_is_counted_in_the_audit(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session)

    async def no_call(db: Any, **kwargs: Any) -> LlmOutcome:
        return LlmOutcome(
            answers=dict.fromkeys(kwargs["questions"]),
            usage=Usage(tokens_in=10, tokens_out=3),
            provider="ollama",
            model="mistral:latest",
            no_tool_call=True,
        )

    _install(monkeypatch, None, _FakeLlm({}))
    monkeypatch.setattr(service, "answer_with_llm", no_call)
    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    [audit] = await _audits(app_session, tenant)
    assert audit.resource["llm_no_tool_call"] is True
    assert audit.decision == "no_answer"


async def test_the_audit_says_nothing_of_a_tool_call_when_the_llm_made_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, usage_rows: list[Any]
) -> None:
    tenant, _ = await _tenant(app_session)
    _install(monkeypatch, None, _FakeLlm({"q1": _yes(0.9, "llm")}))
    async with app_session(tenant) as db:
        await decide(
            db,
            tenant_id=tenant,
            purpose="trigger.precondition",
            context=CONTEXT,
            questions=QUESTIONS,
        )
    [audit] = await _audits(app_session, tenant)
    assert "llm_no_tool_call" not in audit.resource


async def test_a_background_recording_failure_is_logged_and_dropped(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant, _ = await _tenant(app_session, decision={})
    _install(monkeypatch, _FakeAdapter({"q1": _yes(0.97)}), _FakeLlm({}))

    async def broken(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("pool exhausted")

    monkeypatch.setattr(service, "_record", broken)
    async with app_session(tenant) as db:
        answers = await decide(
            db,
            tenant_id=tenant,
            purpose="router.complexity",
            context=CONTEXT,
            questions=QUESTIONS,
            llm_fallback=False,
            record_in_background=True,
        )
    assert answers["q1"] is not None
    with caplog.at_level("WARNING", logger="oc8.decide.service"):
        await service.wait_for_recordings()
    assert not service._RECORDING
    assert any("could not record" in r.getMessage() for r in caplog.records)


async def test_background_writes_past_the_soft_cap_are_skipped_with_ids_only(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A backlog of writes waiting for the pool must not grow without bound:
    past the cap a write is skipped, and the warning names ids, never the
    context or the questions."""
    assert service.MAX_BACKGROUND_RECORDINGS == 2 * (5 + 10)
    monkeypatch.setattr(service, "MAX_BACKGROUND_RECORDINGS", 1)
    tenant, _ = await _tenant(app_session, decision={})
    _install(monkeypatch, _FakeAdapter({"q1": _yes(0.97)}), _FakeLlm({}))
    gate = asyncio.Event()
    calls: list[str] = []

    async def blocked(*_a: Any, purpose: str, **_k: Any) -> None:
        calls.append(purpose)
        await gate.wait()

    monkeypatch.setattr(service, "_record", blocked)
    with caplog.at_level("WARNING", logger="oc8.decide.service"):
        async with app_session(tenant) as db:
            for _ in range(2):
                await decide(
                    db,
                    tenant_id=tenant,
                    purpose="router.complexity",
                    context=CONTEXT,
                    questions=QUESTIONS,
                    llm_fallback=False,
                    record_in_background=True,
                    subject={"run_id": "run-1"},
                )
            await asyncio.sleep(0)
    assert len(service._RECORDING) == 1
    assert calls == ["router.complexity"]
    [line] = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    assert str(tenant) in line and "router.complexity" in line
    assert "SECRET-CONTEXT" not in line and "INSTR-ONE" not in line
    gate.set()
    await service.wait_for_recordings()
    assert not service._RECORDING


async def test_waiting_for_recordings_gives_up_after_its_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())  # type: ignore[arg-type]
    service._RECORDING.add(task)  # type: ignore[arg-type]
    task.add_done_callback(service._recorded)  # type: ignore[arg-type]
    started = time.monotonic()
    with caplog.at_level("WARNING", logger="oc8.decide.service"):
        await service.wait_for_recordings(within_s=0.2)
    assert time.monotonic() - started < 2
    assert any("1 background" in r.getMessage() for r in caplog.records)
    gate.set()
    await service.wait_for_recordings()
    assert not service._RECORDING


async def test_the_app_waits_for_background_writes_at_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from asgi_lifespan import LifespanManager

    from oc8.main import create_app

    seen: list[float | None] = []

    async def fake_wait(*, within_s: float | None = None) -> None:
        seen.append(within_s)

    monkeypatch.setattr(service, "wait_for_recordings", fake_wait)
    async with LifespanManager(create_app()):
        assert seen == []
    assert seen == [service.SHUTDOWN_RECORDING_TIMEOUT_S] == [5.0]
