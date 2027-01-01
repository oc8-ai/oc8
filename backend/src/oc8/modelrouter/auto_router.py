"""Automatic model selection by task complexity (§ plan: Auto LLM routing).

An Auto ``ModelConfig`` (``provider="auto"``) is a virtual catalog entry that
resolves to a concrete tenant model before each completion. Routing is a
policy layer on top of the existing ModelRouter — never a foreign gateway.

Tier order: ``fast`` → ``balanced`` → ``strong``. Escalation is one-way and
latched on the agent run so tool loops stay on the same model.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.modelrouter.speech import not_a_chat_model

logger = logging.getLogger(__name__)

AUTO_PROVIDER = "auto"
AUTO_MODEL = "router"
TIER_ORDER: tuple[str, ...] = ("fast", "balanced", "strong")

# Words that ask for reasoning rather than a lookup. English and German; the
# German ones are stems (`analysier\w*` covers analysiere/analysieren/...)
# because the verb endings vary, and each umlaut also matches its ae/oe/ue
# spelling. `\b` and `\w` are Unicode-aware on str patterns; the text is
# NFC-normalised before matching (`_normalise`) so a decomposed umlaut hits too.
_COMPLEX_KEYWORDS = re.compile(
    r"\b("
    r"analy[sz]e[sd]?|analysis|architect|debug|refactor|migrate|prove|reason|"
    r"step[- ]by[- ]step|complex|multi[- ]?step|compare|evaluate|design|"
    r"implement|algorithm|security|compliance|legal|audit|"
    r"analysier\w*|vergleich\w*|bewert\w*|begr(?:ü|ue)nd\w*|"
    r"schritt f(?:ü|ue)r schritt|architektur\w*|sicherheit\w*|rechtlich\w*|"
    r"vertr(?:a|ä|ae)g\w*|migrier\w*|refaktorier\w*|konzept\w*|strategi\w*|"
    r"entw(?:i|e)rf\w*|implementier\w*"
    r")\b",
    re.IGNORECASE,
)
# A turn this long is a pasted document: strong on its own.
_PASTED_CHARS = 12_000
_UNCERTAIN = re.compile(
    r"\b(i'?m not sure|cannot determine|need more (info|context)|"
    r"unsure|unclear|as an ai)\b",
    re.IGNORECASE,
)

_CASCADE_CHECK_SYSTEM = (
    "You are a strict answer-quality checker for an agent platform. "
    "Given USER (the task) and DRAFT (the model's answer), decide whether the "
    "draft adequately completes the task. Reply with ONLY a JSON object, no "
    'prose: {"adequate": true|false, "reason": "<short>"}. '
    "adequate=false when the draft is incomplete, evasive, contradictory, "
    "obviously wrong, or refuses without a hard constraint."
)
_MAX_CASCADE_EXCERPT = 3000


class ComplexityTier(StrEnum):
    FAST = "fast"
    BALANCED = "balanced"
    STRONG = "strong"


@dataclass
class RoutingDecision:
    """What the auto-router decided (and optionally would have decided)."""

    tier: str
    config_id: uuid.UUID
    reason: str
    signals: dict[str, Any] = field(default_factory=dict)
    shadow_would_tier: str | None = None
    escalated: bool = False
    preference_score: float | None = None


class AutoRouterError(Exception):
    """Misconfigured Auto ModelConfig or missing tier targets."""


def is_auto_config(cfg: m.ModelConfig | None) -> bool:
    return cfg is not None and (cfg.provider or "").lower() == AUTO_PROVIDER


def auto_params(cfg: m.ModelConfig) -> dict[str, Any]:
    return dict(cfg.params or {})


def cascade_verify_enabled(cfg: m.ModelConfig) -> bool:
    return bool(auto_params(cfg).get("cascade_verify"))


def tier_map(cfg: m.ModelConfig) -> dict[str, uuid.UUID]:
    raw = auto_params(cfg).get("tiers") or {}
    if not isinstance(raw, dict):
        raise AutoRouterError("auto ModelConfig.params.tiers must be an object")
    out: dict[str, uuid.UUID] = {}
    for name, value in raw.items():
        key = str(name).strip().lower()
        if key not in TIER_ORDER:
            continue
        try:
            out[key] = uuid.UUID(str(value))
        except ValueError as exc:
            raise AutoRouterError(f"tier {key!r} is not a valid model config id") from exc
    if not out:
        raise AutoRouterError("auto ModelConfig needs at least one of tiers.fast|balanced|strong")
    return out


async def auto_locality(db: AsyncSession, config: m.ModelConfig) -> str:
    """Where an Auto config's completions run. Its own `locality` label
    promises nothing: the router may pick any of its tiers. "local" only when
    every tier is a local model -- so a restricted source is refused up front
    instead of the router failing the run later -- else "cloud"."""
    try:
        tiers = tier_map(config)
    except AutoRouterError:
        return "cloud"
    for tier_id in tiers.values():
        tier = await db.get(m.ModelConfig, tier_id)
        if tier is None or tier.locality != "local":
            return "cloud"
    return "local"


async def config_locality(db: AsyncSession, config: m.ModelConfig) -> str:
    """Where completions on `config` run: its own locality, or for an Auto
    config `auto_locality`. One rule for the in-process engine, the isolated
    control plane and the tools that judge retrieval by it."""
    if is_auto_config(config):
        return await auto_locality(db, config)
    return "local" if config.locality == "local" else "cloud"


async def check_auto_tier_targets(
    db: AsyncSession, tenant_id: uuid.UUID, tiers: dict[str, Any]
) -> None:
    """The rules for what an Auto config's tiers may point at: each target
    exists, belongs to this tenant, is not itself an Auto config and is not a
    speech model. Raises `AutoRouterError` naming the tier. One set of rules
    for the models API and for defaults a deployment provides
    (`oc8.modelrouter.auto_defaults`)."""
    for name, raw_id in tiers.items():
        try:
            cfg_id = uuid.UUID(str(raw_id))
        except ValueError as exc:
            raise AutoRouterError(f"auto tier {name!r} is not a valid model config id") from exc
        target = await db.get(m.ModelConfig, cfg_id)
        if target is None or target.tenant_id != tenant_id:
            raise AutoRouterError(f"auto tier {name!r} points at an unknown model config")
        if is_auto_config(target):
            raise AutoRouterError(f"auto tier {name!r} must not point at another auto model")
        if not_a_chat_model(target):
            raise AutoRouterError(
                f"auto tier {name!r} must not point at a speech or decision model"
            )


def _run_state(run: m.AgentRun | None) -> dict[str, Any]:
    if run is None:
        return {}
    ctx = run.context or {}
    state = ctx.get("auto_router")
    return dict(state) if isinstance(state, dict) else {}


def _store_run_state(run: m.AgentRun | None, state: dict[str, Any]) -> None:
    if run is None:
        return
    ctx = dict(run.context or {})
    ctx["auto_router"] = state
    run.context = ctx


_AFFINITY_KEY = "auto_router_affinity"
#: The format of a stored affinity. Values without it were learned while the
#: estimate put every run that was offered tools on the strong tier, so they
#: say nothing about the agent's work and are read as "none stored".
_AFFINITY_VERSION = 2


def _stored_affinity(agent: m.Agent | None) -> dict[str, Any]:
    raw = (agent.definition or {}).get(_AFFINITY_KEY) if agent is not None else None
    return dict(raw) if isinstance(raw, dict) else {}


def agent_affinity(agent: m.Agent | None) -> dict[str, Any]:
    """Cross-run preferred tier for an agent (same work → same model). Only
    for runs nobody is chatting in: a chat turn is judged on its own text
    (`resolve_auto_config(use_affinity=False)`), or one hard turn would keep
    every later one on the strong tier, since an affinity only ever rises."""
    stored = _stored_affinity(agent)
    return stored if stored.get("v") == _AFFINITY_VERSION else {}


def store_agent_affinity(
    agent: m.Agent | None,
    *,
    tier: str,
    config_id: uuid.UUID,
) -> None:
    """Remember the tier that worked for this agent for the next run."""
    if agent is None or tier not in TIER_ORDER:
        return
    definition = dict(agent.definition or {})
    previous = agent_affinity(agent)
    # Only raise or confirm — never silently drop to a weaker remembered tier
    # from a fluke cheap success after the agent already needed strong.
    if previous.get("tier") in TIER_ORDER:
        if TIER_ORDER.index(tier) < TIER_ORDER.index(str(previous["tier"])):
            return
    definition[_AFFINITY_KEY] = {
        "tier": tier,
        "config_id": str(config_id),
        "v": _AFFINITY_VERSION,
    }
    agent.definition = definition


def remember_agent_route(
    agent: m.Agent | None,
    auto_cfg: m.ModelConfig,
    *,
    run: m.AgentRun | None,
    concrete: m.ModelConfig | None,
    use_affinity: bool = True,
) -> None:
    """Persist affinity from run latch or the concrete model just used.
    Nothing for a chat turn (`use_affinity=False`)."""
    if not use_affinity or agent is None or not is_auto_config(auto_cfg):
        return
    state = _run_state(run)
    tier = str(state.get("tier") or "")
    raw_id = state.get("config_id")
    if tier in TIER_ORDER and raw_id:
        try:
            store_agent_affinity(agent, tier=tier, config_id=uuid.UUID(str(raw_id)))
            return
        except ValueError:
            pass
    if concrete is None:
        return
    try:
        inverse = {str(cfg_id): name for name, cfg_id in tier_map(auto_cfg).items()}
    except AutoRouterError:
        return
    name = inverse.get(str(concrete.id))
    if name:
        store_agent_affinity(agent, tier=name, config_id=concrete.id)


def _normalise(text: str) -> str:
    return unicodedata.normalize("NFC", text or "")


def turn_signals(
    turn_text: str, *, needs_vision: bool = False, attached_chars: int = 0
) -> dict[str, Any]:
    """What `estimate_complexity` looks at, as it goes into the decision log.
    Counts and flags only -- never the text itself."""
    text = _normalise(turn_text)
    return {
        "turn_chars": len(text),
        "attached_chars": max(0, attached_chars),
        "has_code": "```" in text,
        "keyword_hit": bool(_COMPLEX_KEYWORDS.search(text)),
        "needs_vision": needs_vision,
    }


def estimate_complexity(
    *, turn_text: str, needs_vision: bool = False, attached_chars: int = 0
) -> ComplexityTier:
    """Heuristic complexity class — no ML, sub-millisecond.

    Judges the turn being answered: what the person wrote (or the task text of
    a run nobody typed) and whether it carries an image. The system prompt, the
    history and the offered tools are deliberately not inputs: they are the
    same for every turn of an agent, so they would put every turn on one tier.

    `attached_chars` is the text held by files sent with the turn. It counts
    towards the length like pasted text; keywords and code are looked for in
    what the person wrote only, since a document's wording is not a request.
    """
    signals = turn_signals(turn_text, needs_vision=needs_vision, attached_chars=attached_chars)
    chars = signals["turn_chars"] + signals["attached_chars"]

    score = 0
    if needs_vision:
        score += 2
    if chars > _PASTED_CHARS:
        score += 5
    elif chars > 4_000:
        score += 2
    elif chars > 800:
        score += 1
    if signals["keyword_hit"]:
        score += 2
    if signals["has_code"]:
        score += 1

    if score >= 5:
        return ComplexityTier.STRONG
    if score >= 2:
        return ComplexityTier.BALANCED
    return ComplexityTier.FAST


#: The `oc8.decide` purpose of Auto's complexity estimate (threshold, audit).
COMPLEXITY_PURPOSE = "router.complexity"
#: The longest a turn waits for the decision model's network call (the
#: router's guard and the provider, whose own cap is 3 s) before the regex
#: answers: `decide()`'s network deadline. Its database work, on the turn's
#: session, is not counted. Only with a decision model.
COMPLEXITY_DECISION_TIMEOUT_S: float = 4.0
#: The same in decision shadow, where the estimate is only recorded: the
#: turn does not wait long for it.
COMPLEXITY_SHADOW_TIMEOUT_S: float = 1.5
_COMPLEXITY_QUESTION_ID = "complexity"
_COMPLEXITY_LEVELS = 5
#: Run-state keys (`_run_state`): the estimate of the judged turn, and
#: whether the tenant has a decision model at all.
_COMPLEXITY_STATE = "complexity"
_DECISION_MODEL_STATE = "decision_model"


def _complexity_questions() -> dict[str, Any]:
    from oc8.decide.types import Question

    return {
        _COMPLEXITY_QUESTION_ID: Question(
            "score",
            "How much reasoning does answering this need? "
            "1 = trivial lookup, 5 = deep multi-step analysis.",
            levels=_COMPLEXITY_LEVELS,
        )
    }


def _tier_for_score(level: int) -> ComplexityTier:
    if level <= 2:
        return ComplexityTier.FAST
    if level == 3:
        return ComplexityTier.BALANCED
    return ComplexityTier.STRONG


def _turn_key(text: str) -> str:
    """Which turn an estimate is for, without keeping its text."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


async def _decided_tier(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    text: str,
    agent: m.Agent | None,
    contains_restricted: bool,
    timeout_s: float,
    cache: dict[str, Any],
    run_id: uuid.UUID | None = None,
) -> ComplexityTier | None:
    """The decision model's tier for `text`, None for none. Records on
    `cache` that there is no decision model.

    `decide()` runs on `db`, the turn's session, with `timeout_s` as its
    network deadline: no second connection while the call runs. Its usage
    and audit are written afterwards by a background task of `decide()`'s,
    which the turn does not wait for. The call takes one of the
    process's decision slots (`oc8.decide.slots`, shared with trigger
    preconditions) without waiting: with none free the regex answers. The
    slot is held until `decide()` returns, so not during that write."""
    try:
        from oc8.decide import service as decide_service

        if await decide_service.configured_decision_model(db, tenant_id=tenant_id) is None:
            cache[_DECISION_MODEL_STATE] = False
            return None
        cap = await decide_service.decision_context_cap(db, tenant_id=tenant_id)
        if cap is not None and len(text) > cap:
            # A cut context is never trusted without the LLM: asking would
            # only cost time and a call.
            return None
        threshold = await decide_service.purpose_threshold(
            db, tenant_id=tenant_id, purpose=COMPLEXITY_PURPOSE
        )
    except Exception:
        logger.warning("auto router: decision model not checked", exc_info=True)
        return None

    from oc8.decide.slots import decision_slots, take_free_decision_slot

    if decide_service.background_backlog_full():
        # Decisions' usage and audit writes are backed up (a drained pool):
        # ask nothing, so no provider call goes unrecorded or waits inline.
        logger.info("auto router: decision write backlog full, the regex answers")
        return None
    if not await take_free_decision_slot():
        logger.info("auto router: no free decision slot, the regex answers")
        return None
    try:
        # On the turn's own session: `decide()`'s database work runs outside
        # its deadline, and the cap bounds the network call only, so a cut-off
        # call never leaves this session unusable.
        answers = await decide_service.decide(
            db,
            tenant_id=tenant_id,
            purpose=COMPLEXITY_PURPOSE,
            context=text,
            questions=_complexity_questions(),
            agent=agent,
            contains_restricted=contains_restricted,
            llm_fallback=False,
            subject={"run_id": str(run_id)} if run_id is not None else None,
            network_timeout_s=timeout_s,
            # The usage and audit write needs a pooled connection; the turn
            # never waits for it, and the slot is released before it runs.
            record_in_background=True,
        )
    except Exception:
        logger.warning("auto router: complexity decision failed", exc_info=True)
        return None
    finally:
        decision_slots().release()
    answer = answers.get(_COMPLEXITY_QUESTION_ID)
    value = getattr(answer, "value", None)
    if (
        answer is None
        or isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= _COMPLEXITY_LEVELS
        or answer.confidence < threshold
    ):
        return None
    return _tier_for_score(value)


async def estimate_complexity_decided(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    turn_text: str,
    needs_vision: bool,
    attached_chars: int,
    contains_restricted: bool = False,
    agent: m.Agent | None = None,
    timeout_s: float | None = None,
    cache: dict[str, Any] | None = None,
    run_id: uuid.UUID | None = None,
) -> tuple[ComplexityTier, str]:
    """The turn's complexity and where it came from: ``"decision"`` when the
    tenant's decision model scored it confidently, else ``"regex"``
    (`estimate_complexity`).

    Without a decision model nothing is asked: the only cost is reading the
    organisation's settings, which the session usually holds already. With
    one, `decide()` scores the turn (``llm_fallback=False``) within
    `timeout_s` (default `COMPLEXITY_DECISION_TIMEOUT_S`); no answer, an
    unsure one (below the purpose's threshold), an error, the cap reached or
    a turn longer than the decision model reads all mean the regex, and so
    does no free decision slot. `run_id` is the decision audit's subject.
    Restricted content follows `decide()`'s rules: a cloud decision model is
    refused, and the regex answers.

    The decision model reads the text only, so the tier never falls below
    what the attachments and images alone score (`estimate_complexity` on
    an empty text).

    `cache` is the run's router state: the outcome for this turn's text is
    kept there (by a hash, never the text), and so is "no decision model",
    so the later steps of a run, an escalation and a retry ask nothing and
    read nothing. Never raises; a caller's cancellation propagates."""
    regex = estimate_complexity(
        turn_text=turn_text, needs_vision=needs_vision, attached_chars=attached_chars
    )
    state = cache if cache is not None else {}
    if state.get(_DECISION_MODEL_STATE) is False:
        return regex, "regex"
    text = _normalise(turn_text)
    key = _turn_key(text)
    decided: ComplexityTier | None
    cached = state.get(_COMPLEXITY_STATE)
    if isinstance(cached, dict) and cached.get("key") == key:
        raw = cached.get("tier")
        decided = ComplexityTier(raw) if raw in TIER_ORDER else None
    else:
        decided = await _decided_tier(
            db,
            tenant_id=tenant_id,
            text=text,
            agent=agent,
            contains_restricted=contains_restricted,
            timeout_s=COMPLEXITY_DECISION_TIMEOUT_S if timeout_s is None else timeout_s,
            cache=state,
            run_id=run_id,
        )
        if state.get(_DECISION_MODEL_STATE) is not False:
            state[_COMPLEXITY_STATE] = {
                "key": key,
                "tier": decided.value if decided is not None else None,
                "source": "decision" if decided is not None else "regex",
            }
    if decided is None:
        return regex, "regex"
    # What the decision model cannot see: the attachments and the images.
    floor = estimate_complexity(
        turn_text="", needs_vision=needs_vision, attached_chars=attached_chars
    )
    if TIER_ORDER.index(floor.value) > TIER_ORDER.index(decided.value):
        decided = floor
    return decided, "decision"


def _capability_ok(
    cfg: m.ModelConfig,
    *,
    needs_vision: bool,
    approx_tokens: int,
    require_local: bool,
) -> bool:
    if not_a_chat_model(cfg):
        # A speech or decision model cannot answer a chat; a tier pointing at
        # one is skipped.
        return False
    if require_local and cfg.locality != "local":
        return False
    params = cfg.params or {}
    if needs_vision and not bool(params.get("supports_vision")):
        return False
    window = params.get("context_window")
    if isinstance(window, int) and window > 0 and approx_tokens > window:
        return False
    return True


def _approx_tokens(messages: list[Any] | None) -> int:
    total = 0
    for msg in messages or []:
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            total += max(1, len(content) // 4)
    return total


def _pick_tier_name(
    available: dict[str, m.ModelConfig],
    desired: ComplexityTier,
) -> str:
    """Nearest available tier at or above desired; else best below."""
    start = TIER_ORDER.index(desired.value)
    for name in TIER_ORDER[start:]:
        if name in available:
            return name
    for name in reversed(TIER_ORDER[:start]):
        if name in available:
            return name
    return next(iter(available))


def preference_score(
    *,
    messages: list[Any] | None,
    examples: list[dict[str, Any]] | None,
    text: str | None = None,
) -> float | None:
    """Lightweight preference signal in [0, 1] — higher means prefer strong.

    Scores `text` when given (the judged turn), else every message's text.

    Overlap against labeled examples
    ``{"text": "...", "needs_strong": true}``. Learned cascade/task labels use
    the same shape. Returns None when unused.
    """
    if not examples:
        return None
    if text is not None:
        blob = text.lower()
    else:
        blob = " ".join(
            getattr(msg, "content", "") if isinstance(getattr(msg, "content", None), str) else ""
            for msg in (messages or [])
        ).lower()
    if not blob.strip():
        return 0.0
    tokens = set(re.findall(r"[a-z0-9]{3,}", blob))
    if not tokens:
        return 0.0
    strong_hits = 0.0
    weak_hits = 0.0
    for ex in examples:
        if not isinstance(ex, dict):
            continue
        text = str(ex.get("text") or "").lower()
        ex_tokens = set(re.findall(r"[a-z0-9]{3,}", text))
        if not ex_tokens:
            continue
        overlap = len(tokens & ex_tokens) / len(ex_tokens)
        if overlap < 0.15:
            continue
        # Cascade-labeled examples are stronger evidence than static seeds.
        weight = 1.5 if str(ex.get("source") or "").startswith("cascade") else 1.0
        if ex.get("needs_strong"):
            strong_hits += overlap * weight
        else:
            weak_hits += overlap * weight
    total = strong_hits + weak_hits
    if total <= 0:
        return None
    return strong_hits / total


_MAX_LEARNED_EXAMPLES = 200
_MIN_LABEL_CHARS = 24


def preference_examples_for(cfg: m.ModelConfig) -> list[dict[str, Any]]:
    """Static seeds + learned labels from cascade / task outcomes."""
    params = auto_params(cfg)
    out: list[dict[str, Any]] = []
    static = params.get("preference_examples")
    if isinstance(static, list):
        out.extend(ex for ex in static if isinstance(ex, dict))
    learned = params.get("preference_learned")
    if isinstance(learned, list):
        out.extend(ex for ex in learned if isinstance(ex, dict))
    return out


def _prompt_excerpt_for_label(messages: list[Any] | None) -> str:
    for msg in reversed(messages or []):
        if getattr(msg, "role", None) != "user":
            continue
        content = getattr(msg, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip()[:800]
    return ""


def record_preference_label(
    auto_cfg: m.ModelConfig,
    *,
    messages: list[Any] | None,
    needs_strong: bool,
    source: str,
    turn_text: str | None = None,
) -> bool:
    """Append a labeled preference example onto the Auto ModelConfig.

    The example is `turn_text` when given, else the last user message (which
    in an agent run may be a harness reminder -- pass the turn). Ring-buffer
    capped at ``_MAX_LEARNED_EXAMPLES``. No-op when preference router is
    disabled or the prompt excerpt is too short. Returns True when a label
    was stored.
    """
    if not is_auto_config(auto_cfg):
        return False
    params = auto_params(auto_cfg)
    if not bool(params.get("preference_router")):
        return False
    text = turn_text.strip()[:800] if turn_text is not None else _prompt_excerpt_for_label(messages)
    if len(text) < _MIN_LABEL_CHARS:
        return False
    learned = [ex for ex in (params.get("preference_learned") or []) if isinstance(ex, dict)]
    # Skip near-duplicates of the newest label.
    if learned:
        last = str(learned[-1].get("text") or "")
        if last == text and bool(learned[-1].get("needs_strong")) == needs_strong:
            return False
    learned.append(
        {
            "text": text,
            "needs_strong": bool(needs_strong),
            "source": source,
        }
    )
    params["preference_learned"] = learned[-_MAX_LEARNED_EXAMPLES:]
    auto_cfg.params = params
    return True


async def _tier_connected(
    db: AsyncSession,
    cfg: m.ModelConfig,
    *,
    tenant_id: uuid.UUID,
) -> bool:
    """True when this tier can actually be called (credential / local / OAuth).

    Mirrors what the Models providers list means by ``available``, plus an
    explicit skip for ModelConfigs already marked ``health.status=error``.
    """
    health = cfg.health or {}
    if health.get("status") == "error":
        return False

    from oc8.config import get_settings
    from oc8.modelrouter.keys import resolve_model_key
    from oc8.modelrouter.registry import resolve_provider

    entry = await resolve_provider(db, tenant_id=tenant_id, name=cfg.provider)
    if entry is None:
        return False
    # Local runtimes (Ollama) need no tenant key.
    if entry.locality == "local":
        return True

    key = await resolve_model_key(
        db,
        tenant_id=tenant_id,
        provider=entry.canonical,
        credential_id=cfg.credential_id,
    )
    # ChatGPT subscription is always "offered" in the providers list, but
    # without a live OAuth token there is nothing to call.
    if entry.canonical == "openai_chatgpt":
        return key is not None
    return bool(entry.available(get_settings(), key))


async def _load_capable(
    db: AsyncSession,
    tiers: dict[str, uuid.UUID],
    *,
    tenant_id: uuid.UUID,
    needs_vision: bool,
    approx_tokens: int,
    require_local: bool,
) -> dict[str, m.ModelConfig]:
    capable: dict[str, m.ModelConfig] = {}
    for name, cfg_id in tiers.items():
        cfg = await db.get(m.ModelConfig, cfg_id)
        if cfg is None:
            logger.warning("auto router tier %s points at missing model %s", name, cfg_id)
            continue
        if is_auto_config(cfg):
            logger.warning("auto router tier %s must not point at another auto config", name)
            continue
        if not _capability_ok(
            cfg,
            needs_vision=needs_vision,
            approx_tokens=approx_tokens,
            require_local=require_local,
        ):
            continue
        if not await _tier_connected(db, cfg, tenant_id=tenant_id):
            logger.info(
                "auto router skipping tier %s (%s:%s): not connected or unhealthy",
                name,
                cfg.provider,
                cfg.model,
            )
            continue
        capable[name] = cfg
    return capable


async def may_get_restricted(
    db: AsyncSession, config: m.ModelConfig | None, provider: str, *, tenant_id: uuid.UUID
) -> bool:
    """Whether a turn with restricted content can go to this model: the router lets it
    reach Ollama only (`ModelRouter._guard_and_resolve`), and an Auto config picks a local
    tier for it. The primary decides, since a refusal never goes on to a fallback."""
    from oc8.modelrouter.keys import resolve_model_key
    from oc8.modelrouter.router import get_model_router

    if config is not None and is_auto_config(config):
        config = await cheapest_connected_tier(db, config, tenant_id=tenant_id, require_local=True)
        if config is None:
            return False
        provider = config.provider
    key = await resolve_model_key(
        db,
        tenant_id=tenant_id,
        provider=provider,
        credential_id=config.credential_id if config is not None else None,
    )
    return get_model_router().resolve(provider, "", key)[0] == "ollama"


async def cheapest_connected_tier(
    db: AsyncSession,
    auto_cfg: m.ModelConfig,
    *,
    tenant_id: uuid.UUID,
    require_local: bool = False,
) -> m.ModelConfig | None:
    """The lowest tier (``fast`` first) of an Auto config that can be called
    right now, or None. For small housekeeping calls -- a chat's title, a
    decision question -- that need no complexity estimate, no latch and no
    routing-decision log. `require_local` skips tiers not marked local, for
    restricted content."""
    try:
        tiers = tier_map(auto_cfg)
    except AutoRouterError:
        return None
    capable = await _load_capable(
        db,
        tiers,
        tenant_id=tenant_id,
        needs_vision=False,
        approx_tokens=0,
        require_local=require_local,
    )
    return next((capable[name] for name in TIER_ORDER if name in capable), None)


async def strongest_connected_tier(
    db: AsyncSession, auto_cfg: m.ModelConfig, *, tenant_id: uuid.UUID
) -> m.ModelConfig | None:
    """The highest tier (``strong`` first) of an Auto config that can be
    called right now, or None. For a judgement that should not be left to a
    complexity estimate -- grading an agent test's answer."""
    try:
        tiers = tier_map(auto_cfg)
    except AutoRouterError:
        return None
    capable = await _load_capable(
        db,
        tiers,
        tenant_id=tenant_id,
        needs_vision=False,
        approx_tokens=0,
        require_local=False,
    )
    return next((capable[name] for name in reversed(TIER_ORDER) if name in capable), None)


async def resolve_auto_config(
    db: AsyncSession,
    auto_cfg: m.ModelConfig,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    run: m.AgentRun | None = None,
    agent: m.Agent | None = None,
    messages: list[Any] | None = None,
    tools: list[Any] | None = None,
    turn_text: str | None = None,
    attached_chars: int = 0,
    needs_vision: bool = False,
    contains_restricted: bool = False,
    force_escalate: bool = False,
    escalate_reason: str | None = None,
    use_affinity: bool = True,
) -> tuple[m.ModelConfig, RoutingDecision]:
    """Resolve an Auto ModelConfig to a concrete one.

    `turn_text` is what the complexity estimate judges: the person's message
    of this turn, or the task text of a run nobody typed. A caller that has it
    passes it; without it the last user message of `messages` is judged, which
    in an agent run can be a harness reminder or a mid-run note. `messages`
    as a whole only sizes the request against each tier's context window.

    Honours run latch (session affinity) and cross-run agent affinity floor.
    Escalation is one-way. `use_affinity=False` is for a chat turn: the
    agent's stored tier is neither applied nor (by the callers) written, and
    the decision log says it was skipped.
    """
    if not is_auto_config(auto_cfg):
        raise AutoRouterError("resolve_auto_config called with a non-auto ModelConfig")

    params = auto_params(auto_cfg)
    tiers = tier_map(auto_cfg)
    shadow_only = bool(params.get("shadow_only"))
    decision_shadow = bool(params.get("decision_shadow", True))
    use_preference = bool(params.get("preference_router"))
    examples = preference_examples_for(auto_cfg) if use_preference else None
    if examples is not None and not examples:
        examples = None

    state = _run_state(run)
    latched_tier = str(state.get("tier") or "")
    already_escalated = bool(state.get("escalated"))
    stored_tier = str(_stored_affinity(agent).get("tier") or "")
    affinity_tier = str(agent_affinity(agent).get("tier") or "")
    # What became of a stored affinity, for the decision log.
    affinity_note: str | None = None
    if stored_tier and not affinity_tier:
        affinity_note = "ignored_old_format"
    elif affinity_tier and not use_affinity:
        affinity_note = "skipped_chat_turn"
    if affinity_note is not None:
        affinity_tier = ""

    require_local = contains_restricted
    capable = await _load_capable(
        db,
        tiers,
        tenant_id=tenant_id,
        needs_vision=needs_vision,
        approx_tokens=_approx_tokens(messages),
        require_local=require_local,
    )
    if not capable:
        capable = await _load_capable(
            db,
            tiers,
            tenant_id=tenant_id,
            needs_vision=needs_vision,
            approx_tokens=_approx_tokens(messages),
            require_local=False,
        )
    if not capable:
        raise AutoRouterError(
            "no connected models on auto tiers "
            "(configure credentials or fix unhealthy tier targets)"
        )

    judged = turn_text if turn_text is not None else _last_user_text(messages)
    decided, complexity_source = await estimate_complexity_decided(
        db,
        tenant_id=tenant_id,
        turn_text=judged,
        needs_vision=needs_vision,
        attached_chars=attached_chars,
        contains_restricted=contains_restricted,
        agent=agent,
        timeout_s=COMPLEXITY_SHADOW_TIMEOUT_S if decision_shadow else None,
        cache=state,
        run_id=getattr(run, "id", None),
    )
    # Until the decision model is trusted (`decision_shadow`, on unless set
    # off), the regex routes and the decided tier is only recorded.
    decision_would_tier: str | None = None
    if complexity_source == "decision" and decision_shadow:
        decision_would_tier = decided.value
        desired = estimate_complexity(
            turn_text=judged, needs_vision=needs_vision, attached_chars=attached_chars
        )
        complexity_source = "regex"
    else:
        desired = decided
    pref = (
        preference_score(messages=messages, examples=examples, text=judged)
        if use_preference
        else None
    )
    if pref is not None and pref >= 0.55:
        desired = ComplexityTier.STRONG
    elif pref is not None and pref >= 0.35 and desired == ComplexityTier.FAST:
        desired = ComplexityTier.BALANCED

    natural_tier = _pick_tier_name(capable, desired)
    chosen_tier = natural_tier
    escalated = False
    reason = f"complexity={desired.value}"

    # Cross-run agent floor: same agent, same kind of work — skip rediscovery.
    if (
        not force_escalate
        and affinity_tier in capable
        and TIER_ORDER.index(affinity_tier) > TIER_ORDER.index(chosen_tier)
    ):
        chosen_tier = affinity_tier
        reason = "agent_affinity"
        affinity_note = "applied"

    if latched_tier in capable:
        if TIER_ORDER.index(latched_tier) >= TIER_ORDER.index(chosen_tier):
            chosen_tier = latched_tier
            reason = "session_affinity"
        elif TIER_ORDER.index(natural_tier) > TIER_ORDER.index(chosen_tier):
            chosen_tier = natural_tier
            reason = f"complexity_upgrade={desired.value}"

    if already_escalated and latched_tier in capable:
        chosen_tier = latched_tier
        escalated = True
        reason = "escalation_latch"

    if force_escalate:
        start = TIER_ORDER.index(chosen_tier) if chosen_tier in TIER_ORDER else 0
        higher = [n for n in TIER_ORDER[start + 1 :] if n in capable]
        if higher:
            chosen_tier = higher[0]
            escalated = True
            reason = escalate_reason or "escalated"
        else:
            escalated = True
            reason = escalate_reason or "escalated_at_ceiling"

    if require_local and capable[chosen_tier].locality != "local":
        local_tiers = [n for n, c in capable.items() if c.locality == "local"]
        if local_tiers:
            chosen_tier = max(local_tiers, key=lambda n: TIER_ORDER.index(n))
            reason = "restricted_requires_local"
            escalated = True

    if affinity_note == "skipped_chat_turn":
        reason += f" (agent affinity {stored_tier} not applied: chat turn)"
    elif affinity_note == "ignored_old_format":
        reason += f" (agent affinity {stored_tier} ignored: old format)"
    concrete = capable[chosen_tier]
    decision = RoutingDecision(
        tier=chosen_tier,
        config_id=concrete.id,
        reason=reason,
        signals={
            "desired": desired.value,
            "complexity_source": complexity_source,
            **({"decision_would_tier": decision_would_tier} if decision_would_tier else {}),
            "judged": "turn" if turn_text is not None else "last_user_message",
            **turn_signals(judged, needs_vision=needs_vision, attached_chars=attached_chars),
            # Not inputs to the estimate; logged to size the request.
            "n_messages": len(messages or []),
            "n_tools": len(tools or []),
            "contains_restricted": contains_restricted,
            "shadow_only": shadow_only,
            "agent_affinity": stored_tier or None,
            "affinity": affinity_note,
        },
        shadow_would_tier=natural_tier if shadow_only else None,
        escalated=escalated or already_escalated,
        preference_score=pref,
    )

    if shadow_only:
        enforce_tier = (
            latched_tier
            if latched_tier in capable
            else ("balanced" if "balanced" in capable else natural_tier)
        )
        if enforce_tier not in capable:
            enforce_tier = chosen_tier
        concrete = capable[enforce_tier]
        decision = RoutingDecision(
            tier=enforce_tier,
            config_id=concrete.id,
            reason="shadow_only",
            signals=decision.signals,
            shadow_would_tier=natural_tier,
            escalated=False,
            preference_score=pref,
        )

    _store_run_state(
        run,
        {
            "tier": decision.tier,
            "config_id": str(decision.config_id),
            "escalated": bool(decision.escalated),
            "last_reason": decision.reason,
            # `_store_run_state` replaces the whole state: carry the cached
            # estimate forward, so the run asks the decision model once.
            **{k: state[k] for k in (_COMPLEXITY_STATE, _DECISION_MODEL_STATE) if k in state},
        },
    )
    await _log_decision(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        auto_cfg=auto_cfg,
        concrete=concrete,
        decision=decision,
    )
    return concrete, decision


async def escalate_auto_router(
    db: AsyncSession,
    auto_cfg: m.ModelConfig,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    run: m.AgentRun | None,
    reason: str,
    agent: m.Agent | None = None,
    messages: list[Any] | None = None,
    tools: list[Any] | None = None,
    turn_text: str | None = None,
    attached_chars: int = 0,
    needs_vision: bool = False,
    contains_restricted: bool = False,
    use_affinity: bool = True,
) -> tuple[m.ModelConfig, RoutingDecision] | None:
    """Bump one tier and latch. Returns None if already at the top capable tier."""
    if not is_auto_config(auto_cfg):
        return None
    before = str(_run_state(run).get("tier") or "")
    concrete, decision = await resolve_auto_config(
        db,
        auto_cfg,
        tenant_id=tenant_id,
        agent_id=agent_id,
        run=run,
        agent=agent,
        messages=messages,
        tools=tools,
        turn_text=turn_text,
        attached_chars=attached_chars,
        needs_vision=needs_vision,
        contains_restricted=contains_restricted,
        force_escalate=True,
        escalate_reason=reason,
        use_affinity=use_affinity,
    )
    if decision.tier == before:
        return None
    if use_affinity:
        store_agent_affinity(agent, tier=decision.tier, config_id=decision.config_id)
    return concrete, decision


def answer_looks_uncertain(text: str) -> bool:
    """Cheap cascade signal: empty/short or hedging language."""
    stripped = (text or "").strip()
    if len(stripped) < 40:
        return True
    return bool(_UNCERTAIN.search(stripped))


@dataclass
class CascadeVerdict:
    """Whether cascade_verify should bump the tier."""

    escalate: bool
    reason: str
    via: str  # heuristic | self_check | check_failed | skipped


def _last_user_text(messages: list[Any] | None) -> str:
    for msg in reversed(messages or []):
        if getattr(msg, "role", None) != "user":
            continue
        content = getattr(msg, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _parse_adequate(text: str) -> tuple[bool, str] | None:
    try:
        raw = json.loads((text or "").strip())
    except (ValueError, AttributeError):
        # Models sometimes wrap JSON in fences or prose — take the first {...}.
        match = re.search(r"\{[^{}]*\}", text or "", re.DOTALL)
        if not match:
            return None
        try:
            raw = json.loads(match.group(0))
        except ValueError:
            return None
    if not isinstance(raw, dict) or "adequate" not in raw:
        return None
    return bool(raw.get("adequate")), str(raw.get("reason") or "")


async def cascade_should_escalate(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    answer: str,
    messages: list[Any] | None,
    verifier_config: m.ModelConfig,
    contains_restricted: bool = False,
) -> CascadeVerdict:
    """Decide whether a final cheap answer should escalate (FrugalGPT-style).

    1. Heuristic gate (short / hedging) → escalate immediately.
    2. Otherwise a tiny self-check completion on the same (cheap) model.
    Failures degrade to "do not escalate" so cascade never breaks the run.
    """
    if answer_looks_uncertain(answer):
        return CascadeVerdict(True, "heuristic_uncertain", "heuristic")

    question = _last_user_text(messages)
    if not question:
        return CascadeVerdict(False, "no_user_question", "skipped")

    try:
        from oc8.modelrouter import get_model_router
        from oc8.modelrouter.keys import resolve_model_base_url, resolve_model_key
        from oc8.modelrouter.types import CompletionRequest, ModelParams, NeutralMessage

        api_key = await resolve_model_key(
            db,
            tenant_id=tenant_id,
            provider=verifier_config.provider,
            credential_id=verifier_config.credential_id,
        )
        base_url = (verifier_config.params or {}).get("base_url") or await resolve_model_base_url(
            db,
            tenant_id=tenant_id,
            provider=verifier_config.provider,
            credential_id=verifier_config.credential_id,
        )
        user_blob = (
            f"USER:\n{question[:_MAX_CASCADE_EXCERPT]}\n\n"
            f"DRAFT:\n{(answer or '')[:_MAX_CASCADE_EXCERPT]}"
        )
        result = await get_model_router().complete(
            CompletionRequest(
                provider=verifier_config.provider,
                model=verifier_config.model,
                messages=[
                    NeutralMessage(role="system", content=_CASCADE_CHECK_SYSTEM),
                    NeutralMessage(role="user", content=user_blob),
                ],
                tools=[],
                params=ModelParams(temperature=0.0, max_tokens=128),
                tenant_id=tenant_id,
                agent_id=agent_id,
                request_id=uuid.uuid4(),
                contains_restricted=contains_restricted,
                base_url=base_url,
                api_key=api_key,
            )
        )
        parsed = _parse_adequate(result.text)
        if parsed is None:
            return CascadeVerdict(False, "unparseable_check", "check_failed")
        adequate, reason = parsed
        if adequate:
            return CascadeVerdict(False, reason or "adequate", "self_check")
        return CascadeVerdict(True, reason or "inadequate", "self_check")
    except Exception:
        logger.exception("auto cascade self-check failed; skipping escalate")
        return CascadeVerdict(False, "check_exception", "check_failed")


async def _log_decision(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    auto_cfg: m.ModelConfig,
    concrete: m.ModelConfig,
    decision: RoutingDecision,
) -> None:
    resource: dict[str, Any] = {
        "auto_config_id": str(auto_cfg.id),
        "tier": decision.tier,
        "selected": f"{concrete.provider}:{concrete.model}",
        "selected_config_id": str(concrete.id),
        "reason": decision.reason,
        "signals": decision.signals,
        "escalated": decision.escalated,
    }
    if decision.shadow_would_tier is not None:
        resource["shadow_would_tier"] = decision.shadow_would_tier
    decision_would_tier = decision.signals.get("decision_would_tier")
    if decision_would_tier is not None:
        resource["decision_would_tier"] = decision_would_tier
    if decision.preference_score is not None:
        resource["preference_score"] = decision.preference_score
    try:
        await append_event(
            db,
            tenant_id=tenant_id,
            actor_type="agent" if agent_id else "system",
            actor_id=agent_id,
            category="model_router",
            action="auto_route",
            resource=resource,
            decision="route",
        )
    except Exception:
        logger.exception("failed to audit auto_route decision")
