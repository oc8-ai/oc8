"""`decide()`: answer typed questions about a piece of context.

The tenant's decision model (`Organization.settings["decision_model_id"]`, a
model config with the ``decision`` capability) answers first. What it is not
sure of goes to the LLM (`oc8.decide.llm`), and the LLM's answer counts:

- A question is sure when its confidence reaches the purpose's threshold
  (`Organization.settings["decision_thresholds"][purpose]`, 0.5-0.99, default
  0.8). For yes/no the confidence is ``max(p, 1 - p)``.
- A context cut to fit the decision model is never trusted: the decision
  model's answers are dropped, and every question goes to the LLM, which
  reads up to `MAX_CONTEXT_CHARS`. If the LLM gives none, there is none.
- Without a decision model every question goes to the LLM; with
  ``llm_fallback=False`` nothing is asked and every answer is ``None``.

Locality is the router's call (`ModelRouter.guard_decision_async`, before
every dispatch). Restricted content never reaches a cloud decision model: the
guard refuses it, and the LLM path answers with a local model only. If there
is none, every answer is ``None``.

`decide()` never raises for a provider or model problem and never waits more
than `TOTAL_TIMEOUT_S` (or the caller's ``network_timeout_s``) for the
network: what is not answered by then is ``None``. The caller's session is
safe from it: all database work (settings, the model, its key, address and
budget, the LLM fallback model) happens before the deadline, each part in a
savepoint, and the decision model's dispatch touches no database. So a
caller may run `decide()` on its own session, and a cut-off dispatch leaves
that session usable. The LLM path, which writes and may be cut off, runs in
a session of its own. The metering and the audit are written after the
deadline in a short session of their own that commits at once (`_record`):
a caller that rolls back never loses them. A caller's
cancellation propagates. It is never a hard security decision. It raises
`ValueError` only for invalid arguments.

Every call writes one audit event (``category="decision"``) with the purpose,
the question ids and kinds, the answers with confidence and path, who
answered, the ids the LLM re-asked, whether the context was cut and the
caller's `subject` (ids only). The context, the instructions and the options
are never in it. The decision call is metered with ``tokens_out=0``, the
LLM call once with its summed usage."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.config import get_settings
from oc8.db.session import tenant_session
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
from oc8.modelrouter.keys import decision_base_url, resolve_model_key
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
#: The purposes `decide()` is asked for, each with a threshold an org admin
#: may set (`oc8.api.v1.decision_settings`): trigger preconditions
#: (`oc8.events.sources`) and Auto's complexity estimate
#: (`oc8.modelrouter.auto_router`). Literal here: both import this module.
PURPOSES: Final = ("trigger.precondition", "router.complexity")

__all__ = [
    "DECISION_MODEL_KEY",
    "PURPOSES",
    "THRESHOLDS_KEY",
    "TOTAL_TIMEOUT_S",
    "background_backlog_full",
    "configured_decision_model",
    "decide",
    "decision_context_cap",
    "purpose_threshold",
    "stored_thresholds",
    "trim_middle",
    "wait_for_recordings",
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


def _valid_threshold(raw: Any) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        if MIN_THRESHOLD <= float(raw) <= MAX_THRESHOLD:
            return float(raw)
    return None


def stored_thresholds(settings: Mapping[str, Any]) -> dict[str, float]:
    """The valid overrides in `settings` (`Organization.settings`), by
    purpose. A value out of range or of the wrong type counts as none."""
    stored = settings.get(THRESHOLDS_KEY)
    if not isinstance(stored, dict):
        return {}
    valid = {str(k): _valid_threshold(v) for k, v in stored.items()}
    return {k: v for k, v in valid.items() if v is not None}


def _threshold(settings: dict[str, Any], purpose: str) -> float:
    return stored_thresholds(settings).get(purpose, DEFAULT_THRESHOLD)


def _context_cap(provider_cap: int | None) -> int:
    return min(MAX_CONTEXT_CHARS, provider_cap or MAX_CONTEXT_CHARS)


async def decision_context_cap(db: AsyncSession, *, tenant_id: uuid.UUID) -> int | None:
    """How much context the tenant's decision model reads before `decide()`
    cuts it (and drops its answers); None without a decision model. Auto
    uses it to skip asking about a turn the decision model cannot read whole."""
    cfg = await configured_decision_model(db, tenant_id=tenant_id)
    if cfg is None:
        return None
    entry = decision_provider_entry(cfg.provider.strip())
    return _context_cap(entry.max_context_chars) if entry is not None else None


async def purpose_threshold(db: AsyncSession, *, tenant_id: uuid.UUID, purpose: str) -> float:
    """The confidence an answer for `purpose` needs to count as sure: the
    organisation's override, else `DEFAULT_THRESHOLD`. `decide()` returns an
    answer below it that the LLM could not improve on; callers judge it."""
    org = await db.get(m.Organization, tenant_id)
    return _threshold(dict(org.settings or {}) if org is not None else {}, purpose)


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


@dataclass(frozen=True)
class _Who:
    """The ids `_record` writes about the agent: read before a background
    write, which must not touch the caller's session or its objects."""

    id: uuid.UUID
    department_id: uuid.UUID | None

    @classmethod
    def of(cls, agent: m.Agent | None) -> _Who | None:
        return cls(agent.id, agent.department_id) if agent is not None else None


@dataclass
class _Run:
    answers: dict[str, Answer | None]
    decision_request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    llm_request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    decision_provider: str | None = None
    decision_model: str | None = None
    decision: DecisionResult | None = None
    #: Why the decision model gave nothing: ``restricted``, ``not_local``
    #: (marked local, not approved as local), ``unavailable``, ``budget``
    #: or ``error``.
    decision_refused: str | None = None
    cascaded: list[str] = field(default_factory=list)
    context_truncated: bool = False
    llm: LlmOutcome | None = None
    llm_skipped: str | None = None
    timed_out: bool = False


@dataclass
class _Plan:
    """What the database decided before the deadline starts counting
    network time: the settings, the decision request (unguarded) and the
    model the LLM path asks."""

    settings: dict[str, Any] = field(default_factory=dict)
    request: DecisionRequest | None = None
    truncated: bool = False
    llm_config: m.ModelConfig | None = None
    llm_ready: bool = False


async def _plan_decision(
    db: AsyncSession,
    run: _Run,
    plan: _Plan,
    *,
    tenant_id: uuid.UUID,
    context: str,
    questions: dict[str, Question],
    contains_restricted: bool,
) -> None:
    """Settings, the decision model, its key, address and budget. Database
    only; raises what the database raises."""
    org = await db.get(m.Organization, tenant_id)
    plan.settings = dict(org.settings or {}) if org is not None else {}
    cfg = await configured_decision_model(db, tenant_id=tenant_id, settings=plan.settings)
    if cfg is None:
        return
    entry = decision_provider_entry(cfg.provider.strip())
    assert entry is not None  # configured_decision_model checked it
    run.decision_provider, run.decision_model = entry.canonical, cfg.model
    cap = _context_cap(entry.max_context_chars)
    text, plan.truncated = trim_middle(context, cap)
    run.context_truncated = plan.truncated
    budget = await check_provider_budget(db, tenant_id=tenant_id, provider=entry.canonical)
    if budget.exhausted:
        run.decision_refused = "budget"
        return
    plan.request = DecisionRequest(
        provider=cfg.provider,
        model=cfg.model,
        context=text,
        questions=questions,
        tenant_id=tenant_id,
        request_id=run.decision_request_id,
        contains_restricted=contains_restricted,
        base_url=await decision_base_url(
            db,
            tenant_id=tenant_id,
            provider=cfg.provider,
            credential_id=cfg.credential_id,
            params=cfg.params,
        ),
        api_key=await resolve_model_key(
            db, tenant_id=tenant_id, provider=cfg.provider, credential_id=cfg.credential_id
        ),
        locality=cfg.locality,
    )


async def _dispatch_decision(run: _Run, req: DecisionRequest) -> None:
    """Guard, then call. No database. Every provider problem is recorded on
    `run`, never raised; a timeout or a cancellation is."""
    try:
        # Before every dispatch: the address is checked again each time,
        # and the adapter connects to the IP the guard pinned.
        guarded = await get_model_router().guard_decision_async(req)
        adapter = build_decision_adapter(
            guarded.provider, get_settings(), guarded.base_url, guarded.api_key
        )
        run.decision = await adapter.decide(guarded)
    except ClassificationViolation:
        # A model marked local is refused only when it does not prove local;
        # any other model, for restricted content. The LLM path applies its
        # own rules for restricted content.
        run.decision_refused = "not_local" if req.locality == "local" else "restricted"
    except DecisionUnavailable:
        # No answer at all (or the cloud refusal): no retry, the LLM path.
        run.decision_refused = "unavailable"
    except Exception as exc:
        logger.warning("decision call %s failed: %s", run.decision_request_id, type(exc).__name__)
        run.decision_refused = "error"


async def _ask_llm_in_own_session(
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    model_config: m.ModelConfig | None,
    context: str,
    questions: dict[str, Question],
    contains_restricted: bool,
    request_id: uuid.UUID,
) -> LlmOutcome:
    """The LLM path writes too (the fallback chain's audit events), and it
    may be cut off by the deadline. It runs in a session of its own, so a
    cancelled statement can never leave the caller's session unusable."""
    async with tenant_session(tenant_id) as llm_db:
        return await answer_with_llm(
            llm_db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            model_config=model_config,
            context=context,
            questions=questions,
            contains_restricted=contains_restricted,
            request_id=request_id,
        )


#: How long a cut-off LLM call may take to clean up its own session.
_CLEANUP_S: Final = 2.0


def _retrieve(task: asyncio.Future[Any]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.debug("decide: a cut-off llm task ended with %s", type(exc).__name__)


async def _within(deadline: float, coro: Any) -> Any:
    """`coro` as a task until `deadline` (loop time). On time-out the task is
    cancelled and given `_CLEANUP_S` to close its session, and `TimeoutError`
    is raised. The caller's task is never cancelled for it, so a caller's
    cancellation still propagates as it is."""
    task = asyncio.ensure_future(coro)
    # Whatever the task ends with after it was left behind is retrieved, so
    # it never surfaces as "Task exception was never retrieved".
    task.add_done_callback(_retrieve)
    remaining = deadline - asyncio.get_running_loop().time()
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, remaining))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task in done:
        return task.result()
    task.cancel()
    await asyncio.wait({task}, timeout=_CLEANUP_S)
    raise TimeoutError


async def _meter(db: AsyncSession, run: _Run, *, tenant_id: uuid.UUID, agent: _Who | None) -> None:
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
    agent: _Who | None,
    contains_restricted: bool,
    subject: Mapping[str, str] | None,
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
    if llm is not None and llm.no_tool_call:
        # Counted per call, so the rate of LLM answers without the forced
        # tool call shows in the audit log.
        resource["llm_no_tool_call"] = True
    if subject:
        resource["subject"] = {str(k): str(v) for k, v in subject.items()}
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


async def _record(
    run: _Run,
    *,
    tenant_id: uuid.UUID,
    purpose: str,
    questions: dict[str, Question],
    agent: _Who | None,
    contains_restricted: bool,
    subject: Mapping[str, str] | None,
) -> None:
    """The metering and the audit, in a short session of their own that
    commits at once: the provider was called whatever becomes of the
    caller's transaction, so a caller that rolls back (a failed turn) never
    takes the usage or the audit event with it. Never fails `decide()`."""
    try:
        async with tenant_session(tenant_id) as rec:
            await _meter(rec, run, tenant_id=tenant_id, agent=agent)
            await _audit(
                rec,
                run,
                tenant_id=tenant_id,
                purpose=purpose,
                questions=questions,
                agent=agent,
                contains_restricted=contains_restricted,
                subject=subject,
            )
    except Exception:
        logger.warning("decide %s: could not record the call", purpose, exc_info=True)


#: Background writes (`decide(record_in_background=True)`): a strong
#: reference until each ends, so none is collected half-way.
_RECORDING: set[asyncio.Task[None]] = set()
#: Background writes allowed to wait at once: twice the database pool
#: (`oc8.db.engine` keeps SQLAlchemy's 5 + 10). A backlog waiting for a
#: drained pool must not grow unbounded, and a provider call that happened is
#: never left unmetered: a caller checks `background_backlog_full()` before it
#: dispatches (Auto then asks nothing), and a write that finds the backlog
#: full anyway runs inline (backpressure), never skipped.
MAX_BACKGROUND_RECORDINGS: int = 2 * (5 + 10)
#: How long the app's shutdown waits for background writes (`oc8.main`).
SHUTDOWN_RECORDING_TIMEOUT_S: Final = 5.0


def background_backlog_full() -> bool:
    """Whether background writes are at their cap: a caller that would
    record in the background should not dispatch now."""
    return len(_RECORDING) >= MAX_BACKGROUND_RECORDINGS


def _recorded(task: asyncio.Task[None]) -> None:
    _RECORDING.discard(task)
    if task.cancelled():
        logger.warning("decide: a background usage and audit write was cancelled")
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            "decide: could not record the call in the background: %s", type(exc).__name__
        )


async def wait_for_recordings(*, within_s: float | None = None) -> None:
    """Until every background write has ended, or `within_s` seconds have
    passed (the app's shutdown). What is still pending then is logged, and
    lost when the process stops."""
    loop = asyncio.get_running_loop()
    deadline = None if within_s is None else loop.time() + within_s
    while _RECORDING:
        remaining = None if deadline is None else deadline - loop.time()
        if remaining is not None and remaining <= 0:
            logger.warning(
                "decide: %d background usage and audit write(s) still pending", len(_RECORDING)
            )
            return
        await asyncio.wait(set(_RECORDING), timeout=remaining)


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
    subject: Mapping[str, str] | None = None,
    network_timeout_s: float | None = None,
    record_in_background: bool = False,
) -> dict[str, Answer | None]:
    """Each question's answer, ``None`` where there is none.

    `purpose` names the caller (``trigger.precondition``, ``router.complexity``)
    for the threshold and the audit. `model_config` is the LLM to fall back on
    (else the agent's pinned model, else the default). An answer below the
    threshold that the LLM could not improve on is returned as it is, with its
    confidence: callers judge it. An answer from a context cut to fit the
    decision model is never returned. `subject` names what is decided about,
    ids only (``{"trigger_id": ..., "event_key": ...}``), for the audit.

    `network_timeout_s` (default `TOTAL_TIMEOUT_S`) is the deadline, and it
    counts network time only: the planning before the dispatch runs on `db`
    outside it, each part in a savepoint, the metering and the audit after
    it in a short session of their own, and only the provider calls are
    bounded. A caller with a short cap of its own (Auto) passes it here and
    runs `decide()` on its own session; with ``llm_fallback=False`` it takes
    a second connection only for that short write, after the dispatch. A
    dispatch cut off by the deadline, or by a caller's cancellation, never
    touches `db` (the guard and the adapter use no database).

    Raises `ValueError` only for an invalid purpose, context, question set or
    timeout.

    `record_in_background`: the usage and audit write runs as a task of its
    own, and `decide()` returns as soon as the answers are in. For a caller
    on a hot path (Auto) that must not wait for a pooled connection after
    the network call. A write lost because the process stops first is not
    recovered."""
    if not isinstance(purpose, str) or not PURPOSE_RE.match(purpose):
        raise ValueError(f"purpose {purpose!r} must match {PURPOSE_RE.pattern}")
    if not isinstance(context, str):
        raise ValueError("context must be a string")
    validate_questions(questions)
    if network_timeout_s is None:
        network_timeout_s = TOTAL_TIMEOUT_S
    if not network_timeout_s > 0 or math.isinf(network_timeout_s):
        raise ValueError("network_timeout_s must be a positive number of seconds")

    run = _Run(answers=dict.fromkeys(questions))
    plan = _Plan()

    # 1. The database, before any network call and outside the deadline:
    #    a cancelled statement could leave the caller's session unusable.
    #    Each part in a savepoint, so a failing statement is rolled back to
    #    it and the caller's transaction stays usable.
    try:
        async with db.begin_nested():
            await _plan_decision(
                db,
                run,
                plan,
                tenant_id=tenant_id,
                context=context,
                questions=questions,
                contains_restricted=contains_restricted,
            )
    except Exception as exc:
        logger.warning("decide %s: no decision model: %s", purpose, type(exc).__name__)
        plan.request = None
        if run.decision_provider:
            run.decision_refused = "error"
    if llm_fallback:
        try:
            async with db.begin_nested():
                plan.llm_config = await fallback_model(
                    db,
                    tenant_id=tenant_id,
                    agent=agent,
                    explicit=model_config,
                    restricted=contains_restricted,
                )
            plan.llm_ready = True
        except Exception as exc:
            logger.warning("decide %s: no llm model: %s", purpose, type(exc).__name__)
            run.llm_skipped = "error"

    # The deadline counts network time only, from here.
    deadline = asyncio.get_running_loop().time() + network_timeout_s

    # 2. The decision model: network only, within the deadline.
    if plan.request is not None:
        try:
            async with asyncio.timeout_at(deadline):
                await _dispatch_decision(run, plan.request)
        except TimeoutError:
            run.timed_out = True
            logger.info("decide %s timed out after %ss", purpose, network_timeout_s)

    pending = list(questions)
    if run.decision is not None:
        result = replace(run.decision, context_truncated=plan.truncated)
        run.decision = result
        threshold = _threshold(plan.settings, purpose)
        sure: set[str] = set()
        for qid in questions:
            answer = result.answers.get(qid)
            if not isinstance(answer, Answer) or answer.path != "decision":
                continue
            # A cut context is never trusted, however sure the model is:
            # its answer is no answer, and only the LLM's counts.
            if plan.truncated:
                continue
            run.answers[qid] = answer
            if answer.confidence >= threshold:
                sure.add(qid)
        pending = [qid for qid in questions if qid not in sure]

    # 3. The LLM: in a session of its own, within what is left.
    if pending and llm_fallback and plan.llm_ready and not run.timed_out:
        if (
            contains_restricted
            and plan.llm_config is None
            and locality_for_provider(get_settings().default_model_provider) != "local"
        ):
            # No local model to ask: the router would refuse anyway.
            run.llm_skipped = "no_local_model"
        else:
            llm_text, llm_truncated = trim_middle(context, MAX_CONTEXT_CHARS)
            run.context_truncated = run.context_truncated or llm_truncated
            if run.decision_provider:
                # Re-asked: only when the LLM call really runs.
                run.cascaded = list(pending)
            try:
                outcome = await _within(
                    deadline,
                    _ask_llm_in_own_session(
                        tenant_id=tenant_id,
                        agent_id=agent.id if agent is not None else None,
                        model_config=plan.llm_config,
                        context=llm_text,
                        questions={qid: questions[qid] for qid in pending},
                        contains_restricted=contains_restricted,
                        request_id=run.llm_request_id,
                    ),
                )
            except TimeoutError:
                run.timed_out = True
                logger.info("decide %s timed out after %ss", purpose, network_timeout_s)
            except Exception as exc:
                logger.warning("decide %s: llm path failed: %s", purpose, type(exc).__name__)
            else:
                run.llm = outcome
                for qid, answer in outcome.answers.items():
                    if answer is not None:
                        run.answers[qid] = answer
    record = _record(
        run,
        tenant_id=tenant_id,
        purpose=purpose,
        questions=questions,
        agent=_Who.of(agent),
        contains_restricted=contains_restricted,
        subject=dict(subject) if subject else None,
    )
    # Backlog full: written inline, so the caller waits (backpressure); a
    # call that happened is never left unmetered or unaudited.
    if record_in_background and not background_backlog_full():
        task = asyncio.create_task(record)
        _RECORDING.add(task)
        task.add_done_callback(_recorded)
    else:
        await record
    return dict(run.answers)
