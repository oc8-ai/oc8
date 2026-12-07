"""`decide()`: answer typed questions about a piece of context.

The tenant's decision model (`Organization.settings["decision_model_id"]`, a
model config with the ``decision`` capability) answers first. What it is not
sure of goes to the LLM (`oc8.decide.llm`), and the LLM's answer counts:

- A question is sure when its confidence reaches the purpose's threshold
  (`Organization.settings["decision_thresholds"][purpose]`, 0.5-0.99, default
  0.8). For yes/no the confidence is ``max(p, 1 - p)``.
- A context cut to fit the decision model is never trusted: every question
  then goes to the LLM, which reads up to `MAX_CONTEXT_CHARS`.
- Without a decision model every question goes to the LLM; with
  ``llm_fallback=False`` nothing is asked and every answer is ``None``.

Locality is the router's call (`ModelRouter.guard_decision_async`, before
every dispatch). Restricted content never reaches a cloud decision model: the
guard refuses it, and the LLM path answers with a local model only. If there
is none, every answer is ``None``.

`decide()` never raises for a provider or model problem and never waits more
than `TOTAL_TIMEOUT_S`: what is not answered by then is ``None``. It is never
a hard security decision. It raises `ValueError` only for invalid arguments.

Every call writes one audit event (``category="decision"``) with the purpose,
the question ids and kinds, the answers with confidence and path, who
answered, the ids the cascade re-asked and whether the context was cut. The
context, the instructions and the options are never in it. The decision call
is metered with ``tokens_out=0``, the LLM call once with its summed usage."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.config import get_settings
from oc8.decide.llm import LlmOutcome, answer_with_llm, fallback_model
from oc8.decide.types import (
    MAX_CONTEXT_CHARS,
    Answer,
    DecisionRequest,
    DecisionResult,
    DecisionUnavailable,
    Question,
    validate_questions,
)
from oc8.metering.provider_budget import check_provider_budget
from oc8.metering.usage import record_usage
from oc8.modelrouter.keys import resolve_model_base_url, resolve_model_key
from oc8.modelrouter.registry import build_decision_adapter, decision_provider_entry
from oc8.modelrouter.router import (
    ClassificationViolation,
    get_model_router,
    locality_for_provider,
)
from oc8.modelrouter.speech import is_decision_model

logger = logging.getLogger(__name__)

#: The longest `decide()` waits, the LLM cascade included.
TOTAL_TIMEOUT_S: float = 20.0
DEFAULT_THRESHOLD: Final = 0.8
MIN_THRESHOLD: Final = 0.5
MAX_THRESHOLD: Final = 0.99
#: `Organization.settings` keys.
DECISION_MODEL_KEY: Final = "decision_model_id"
THRESHOLDS_KEY: Final = "decision_thresholds"
PURPOSE_RE: Final = re.compile(r"^[a-z]+(\.[a-z_]+)+$")

__all__ = [
    "DECISION_MODEL_KEY",
    "THRESHOLDS_KEY",
    "TOTAL_TIMEOUT_S",
    "configured_decision_model",
    "decide",
    "trim_middle",
]


def trim_middle(text: str, cap: int) -> tuple[str, bool]:
    """`text` cut to at most `cap` characters by dropping its middle, with a
    marker where the middle was (like `modelrouter.trim`: the start says what
    it is, the end is the latest). Returns the text and whether it was cut."""
    if len(text) <= cap:
        return text, False
    omitted = len(text) - cap
    for _ in range(3):
        marker = f"\n[... {omitted} characters omitted ...]\n"
        keep = cap - len(marker)
        if keep < 2:
            return text[:cap], True
        omitted = len(text) - keep
    head = keep - keep // 2
    tail = keep // 2
    return text[:head] + marker + text[len(text) - tail :], True


def _threshold(settings: dict[str, Any], purpose: str) -> float:
    stored = settings.get(THRESHOLDS_KEY)
    raw = stored.get(purpose) if isinstance(stored, dict) else None
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        if MIN_THRESHOLD <= float(raw) <= MAX_THRESHOLD:
            return float(raw)
    return DEFAULT_THRESHOLD


async def configured_decision_model(
    db: AsyncSession, *, tenant_id: uuid.UUID, settings: dict[str, Any] | None = None
) -> m.ModelConfig | None:
    """The tenant's decision model, read live. A stale pick (gone, another
    tenant's, no longer a decision model or provider) counts as none."""
    if settings is None:
        org = await db.get(m.Organization, tenant_id)
        settings = (org.settings or {}) if org is not None else {}
    raw = settings.get(DECISION_MODEL_KEY)
    if not raw:
        return None
    try:
        cfg = await db.get(m.ModelConfig, uuid.UUID(str(raw)))
    except ValueError:
        return None
    if cfg is None or cfg.tenant_id != tenant_id or not is_decision_model(cfg):
        return None
    if decision_provider_entry(cfg.provider.strip()) is None:
        return None
    return cfg


async def _base_url(db: AsyncSession, cfg: m.ModelConfig, tenant_id: uuid.UUID) -> str | None:
    stored = (cfg.params or {}).get("base_url")
    if stored:
        return str(stored)
    return await resolve_model_base_url(
        db, tenant_id=tenant_id, provider=cfg.provider, credential_id=cfg.credential_id
    )


@dataclass
class _Run:
    answers: dict[str, Answer | None]
    decision_request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    llm_request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    decision_provider: str | None = None
    decision_model: str | None = None
    decision: DecisionResult | None = None
    #: Why the decision model gave nothing: ``restricted``, ``unavailable``,
    #: ``budget`` or ``error``.
    decision_refused: str | None = None
    cascaded: list[str] = field(default_factory=list)
    context_truncated: bool = False
    llm: LlmOutcome | None = None
    llm_skipped: str | None = None
    timed_out: bool = False


async def _ask_decision_model(
    db: AsyncSession,
    cfg: m.ModelConfig,
    *,
    tenant_id: uuid.UUID,
    context: str,
    questions: dict[str, Question],
    contains_restricted: bool,
    request_id: uuid.UUID,
) -> DecisionResult:
    """One call, guarded right before dispatch. Raises what the guard or the
    adapter raises."""
    api_key = await resolve_model_key(
        db, tenant_id=tenant_id, provider=cfg.provider, credential_id=cfg.credential_id
    )
    req = DecisionRequest(
        provider=cfg.provider,
        model=cfg.model,
        context=context,
        questions=questions,
        tenant_id=tenant_id,
        request_id=request_id,
        contains_restricted=contains_restricted,
        base_url=await _base_url(db, cfg, tenant_id),
        api_key=api_key,
        locality=cfg.locality,
    )
    # Before every dispatch: the address is checked again each time, and the
    # adapter connects to the IP the guard pinned.
    guarded = await get_model_router().guard_decision_async(req)
    budget = await check_provider_budget(db, tenant_id=tenant_id, provider=guarded.provider)
    if budget.exhausted:
        raise _BudgetUsedUp
    adapter = build_decision_adapter(
        guarded.provider, get_settings(), guarded.base_url, guarded.api_key
    )
    return await adapter.decide(guarded)


class _BudgetUsedUp(Exception):
    pass


async def _run(
    db: AsyncSession,
    run: _Run,
    *,
    tenant_id: uuid.UUID,
    purpose: str,
    context: str,
    questions: dict[str, Question],
    agent: m.Agent | None,
    model_config: m.ModelConfig | None,
    contains_restricted: bool,
    llm_fallback: bool,
) -> None:
    org = await db.get(m.Organization, tenant_id)
    settings: dict[str, Any] = (org.settings or {}) if org is not None else {}
    cfg = await configured_decision_model(db, tenant_id=tenant_id, settings=settings)
    if cfg is None and not llm_fallback:
        return

    pending = list(questions)
    if cfg is not None:
        entry = decision_provider_entry(cfg.provider.strip())
        assert entry is not None  # configured_decision_model checked it
        cap = min(MAX_CONTEXT_CHARS, entry.max_context_chars or MAX_CONTEXT_CHARS)
        text, truncated = trim_middle(context, cap)
        run.context_truncated = truncated
        run.decision_provider, run.decision_model = entry.canonical, cfg.model
        try:
            result = await _ask_decision_model(
                db,
                cfg,
                tenant_id=tenant_id,
                context=text,
                questions=questions,
                contains_restricted=contains_restricted,
                request_id=run.decision_request_id,
            )
        except ClassificationViolation:
            # This model may not see this content; the LLM path applies its
            # own rules for restricted content.
            run.decision_refused = "restricted"
        except DecisionUnavailable:
            # No answer at all (or the cloud refusal): no retry, the LLM path.
            run.decision_refused = "unavailable"
        except _BudgetUsedUp:
            run.decision_refused = "budget"
        except Exception as exc:
            logger.warning(
                "decision call %s failed: %s", run.decision_request_id, type(exc).__name__
            )
            run.decision_refused = "error"
        else:
            result = replace(result, context_truncated=truncated)
            run.decision = result
            threshold = _threshold(settings, purpose)
            sure: set[str] = set()
            for qid in questions:
                answer = result.answers.get(qid)
                if not isinstance(answer, Answer) or answer.path != "decision":
                    continue
                run.answers[qid] = answer
                # A cut context is never trusted, however sure the model is.
                if not truncated and answer.confidence >= threshold:
                    sure.add(qid)
            pending = [qid for qid in questions if qid not in sure]
        if llm_fallback:
            run.cascaded = list(pending)

    if not pending or not llm_fallback:
        return
    llm_text, llm_truncated = trim_middle(context, MAX_CONTEXT_CHARS)
    run.context_truncated = run.context_truncated or llm_truncated
    chosen = await fallback_model(
        db, tenant_id=tenant_id, agent=agent, explicit=model_config, restricted=contains_restricted
    )
    if (
        contains_restricted
        and chosen is None
        and locality_for_provider(get_settings().default_model_provider) != "local"
    ):
        # No local model to ask: the router would refuse anyway.
        run.llm_skipped = "no_local_model"
        return
    outcome = await answer_with_llm(
        db,
        tenant_id=tenant_id,
        agent_id=agent.id if agent is not None else None,
        model_config=chosen,
        context=llm_text,
        questions={qid: questions[qid] for qid in pending},
        contains_restricted=contains_restricted,
        request_id=run.llm_request_id,
    )
    run.llm = outcome
    for qid, answer in outcome.answers.items():
        if answer is not None:
            run.answers[qid] = answer


async def _meter(
    db: AsyncSession, run: _Run, *, tenant_id: uuid.UUID, agent: m.Agent | None
) -> None:
    """Never fails `decide()`: each row in its own savepoint."""
    who: dict[str, Any] = {
        "agent_id": agent.id if agent is not None else None,
        "department_id": agent.department_id if agent is not None else None,
    }
    if run.decision is not None and run.decision_provider and run.decision_model:
        try:
            async with db.begin_nested():
                await record_usage(
                    db,
                    tenant_id=tenant_id,
                    request_id=run.decision_request_id,
                    model=run.decision_model,
                    provider=run.decision_provider,
                    tokens_in=run.decision.tokens_in,
                    tokens_out=0,
                    **who,
                )
        except Exception:
            logger.warning("decide: could not record the decision call's usage", exc_info=True)
    outcome = run.llm
    if outcome is not None and outcome.provider and outcome.model:
        try:
            async with db.begin_nested():
                await record_usage(
                    db,
                    tenant_id=tenant_id,
                    request_id=run.llm_request_id,
                    model=outcome.model,
                    provider=outcome.provider,
                    tokens_in=outcome.usage.tokens_in,
                    tokens_out=outcome.usage.tokens_out,
                    cache_read_tokens=outcome.usage.cache_read_tokens,
                    cache_write_tokens=outcome.usage.cache_write_tokens,
                    **who,
                )
        except Exception:
            logger.warning("decide: could not record the llm call's usage", exc_info=True)


def _answer_record(answer: Answer | None) -> dict[str, Any] | None:
    if answer is None:
        return None
    return {"value": answer.value, "confidence": answer.confidence, "path": answer.path}


async def _audit(
    db: AsyncSession,
    run: _Run,
    *,
    tenant_id: uuid.UUID,
    purpose: str,
    questions: dict[str, Question],
    agent: m.Agent | None,
    contains_restricted: bool,
) -> None:
    """One event per call. Never the context, the instructions or the options."""
    llm = run.llm
    resource: dict[str, Any] = {
        "purpose": purpose,
        "provider": run.decision_provider or (llm.provider if llm else None),
        "model": run.decision_model or (llm.model if llm else None),
        "llm_provider": llm.provider if llm else None,
        "llm_model": llm.model if llm else None,
        "questions": {qid: q.kind for qid, q in questions.items()},
        "answers": {qid: _answer_record(a) for qid, a in run.answers.items()},
        "cascaded": run.cascaded,
        "context_truncated": run.context_truncated,
        "contains_restricted": contains_restricted,
        "timed_out": run.timed_out,
    }
    if run.decision_refused:
        resource["decision_refused"] = run.decision_refused
    if run.llm_skipped:
        resource["llm_skipped"] = run.llm_skipped
    answered = any(a is not None for a in run.answers.values())
    try:
        async with db.begin_nested():
            await append_event(
                db,
                tenant_id=tenant_id,
                actor_type="agent" if agent is not None else "system",
                actor_id=agent.id if agent is not None else None,
                category="decision",
                action=purpose,
                resource=resource,
                decision="answered" if answered else "no_answer",
            )
    except Exception:
        logger.warning("decide: could not write the audit event", exc_info=True)


async def decide(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    purpose: str,
    context: str,
    questions: dict[str, Question],
    agent: m.Agent | None = None,
    model_config: m.ModelConfig | None = None,
    contains_restricted: bool = False,
    llm_fallback: bool = True,
) -> dict[str, Answer | None]:
    """Each question's answer, ``None`` where there is none.

    `purpose` names the caller (``trigger.precondition``, ``router.complexity``)
    for the threshold and the audit. `model_config` is the LLM to fall back on
    (else the agent's pinned model, else the default). An answer below the
    threshold that the LLM could not improve on is returned as it is, with its
    confidence: callers judge it. Raises `ValueError` only for an invalid
    purpose, context or question set."""
    if not isinstance(purpose, str) or not PURPOSE_RE.match(purpose):
        raise ValueError(f"purpose {purpose!r} must match {PURPOSE_RE.pattern}")
    if not isinstance(context, str):
        raise ValueError("context must be a string")
    validate_questions(questions)

    run = _Run(answers=dict.fromkeys(questions))
    try:
        async with asyncio.timeout(TOTAL_TIMEOUT_S):
            await _run(
                db,
                run,
                tenant_id=tenant_id,
                purpose=purpose,
                context=context,
                questions=questions,
                agent=agent,
                model_config=model_config,
                contains_restricted=contains_restricted,
                llm_fallback=llm_fallback,
            )
    except TimeoutError:
        run.timed_out = True
        logger.info("decide %s timed out after %ss", purpose, TOTAL_TIMEOUT_S)
    except Exception as exc:
        # Never a hard failure: what is not answered is None.
        logger.warning("decide %s failed: %s", purpose, type(exc).__name__)
    await _meter(db, run, tenant_id=tenant_id, agent=agent)
    await _audit(
        db,
        run,
        tenant_id=tenant_id,
        purpose=purpose,
        questions=questions,
        agent=agent,
        contains_restricted=contains_restricted,
    )
    return dict(run.answers)
