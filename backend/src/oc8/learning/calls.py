"""The gates every learning model call passes, and the call itself.

An agent learns from outcomes with small model calls of its own: confirming
that a chat message corrects an answer (`learning.corrections`), judging an
unattended run (`learning.judge`), reflecting on a bad run. Each one is work
nobody asked for, so each one is gated:

* **Switches** -- the agent's own "learn from outcomes" switch and the
  tenant's (`learning_switched_on`). Read defensively: a switch not stored
  yet is on.
* **Nothing learnt from rehearsals or temporary chats.**
* **Budgets** -- a stopped tenant or department budget stops learning.
* **A daily cap per agent** -- `LEARNING_DAILY_CAP` calls a UTC day, shared
  by every kind of learning call. Counted in `tool_usage_counter` under the
  agent and the internal key `LEARNING_COUNTER_KEY`, by the same one-statement
  upsert as a guardrail's usage limit (`agent.usage_limits.take`), so two
  parallel jobs cannot both take the last call.
* **Locality** -- an agent kept on a local model, or a run that read
  restricted material, is learnt about on a local model or not at all: the
  call goes out with `contains_restricted`, so the router refuses any cloud
  model, and without a local model there is no call.

The model is the one the agent's LLM path asks for small questions
(`decide.llm.fallback_model`: the pinned model, an Auto config's cheapest
connected tier), else the deployment's default. Every call is metered on the
tenant and the agent's department with `purpose="learning"`, for no member.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.usage_limits import take, used
from oc8.authz.pdp import UsageLimit
from oc8.chat.temporary import in_temporary_chat
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.decide.llm import agent_dispatches_locally, fallback_model
from oc8.knowledge.embedding_policy import live_model_locality
from oc8.learning.outcomes import _NO_LEARNING_SOURCES
from oc8.memory.router import keeps_nothing_of
from oc8.metering.budget import check_budget
from oc8.metering.usage import record_usage
from oc8.modelrouter.fallback import complete_with_fallback
from oc8.modelrouter.registry import canonical_provider
from oc8.modelrouter.router import get_model_router, locality_for_provider
from oc8.modelrouter.types import CompletionResult, ModelParams, NeutralMessage

logger = logging.getLogger(__name__)

#: Learning model calls per agent and UTC day: reflections, judges and
#: correction checks together.
LEARNING_DAILY_CAP: Final = 20
#: The metering label of a learning call (`token_usage_record.purpose`).
LEARNING_PURPOSE: Final = "learning"
#: The counter key of the daily cap in `tool_usage_counter`, beside the
#: guardrail limits' connection keys (as `agent.notify_owner` keeps its own).
LEARNING_COUNTER_KEY: Final = "@learning"
#: The tenant switch: `Organization.settings[LEARNING_TENANT_SETTING]`; only an
#: explicit False switches learning off.
LEARNING_TENANT_SETTING: Final = "learn_from_outcomes"

_LIMIT: Final = UsageLimit(tools=("learning",), max=LEARNING_DAILY_CAP, per="day")
#: Room for a thinking model to finish a one-word answer.
_MAX_TOKENS: Final = 512
#: Providers that take an OpenAI-shaped `reasoning_effort` (as `chat.titles`).
_THINK_OFF_PROVIDERS: Final = frozenset({"openai_compatible", "openai"})


async def learning_switched_on(db: AsyncSession, *, agent: m.Agent, tenant_id: uuid.UUID) -> bool:
    """Whether the agent and its tenant let the agent learn. A switch not
    stored (yet) is on; only an explicit False is off."""
    if getattr(agent, "learn_from_outcomes", True) is False:
        return False
    org = await db.get(m.Organization, tenant_id)
    settings = (org.settings or {}) if org is not None else {}
    return settings.get(LEARNING_TENANT_SETTING, True) is not False


async def learning_allowed(
    db: AsyncSession, *, agent: m.Agent, tenant_id: uuid.UUID, run: m.AgentRun
) -> bool:
    """Whether a learning call about `run` may be made at all: the switches
    are on, the run is no rehearsal, in no temporary chat and holds nothing of
    somebody's own, neither budget is stopped and the agent's daily cap has
    room. Takes nothing from the cap (`charge_learning_call` does)."""
    if agent.tenant_id != tenant_id or run.tenant_id != tenant_id or run.agent_id != agent.id:
        return False
    if run.source in _NO_LEARNING_SOURCES:
        return False
    if await in_temporary_chat(db, run.context):
        return False
    if await keeps_nothing_of(db, agent, run.id):
        return False
    if not await learning_switched_on(db, agent=agent, tenant_id=tenant_id):
        return False
    budget = await check_budget(db, tenant_id=tenant_id, department_id=agent.department_id)
    if budget.hard_exceeded:
        return False
    spent = await used(
        db,
        tenant_id=tenant_id,
        agent_id=agent.id,
        tool_key=LEARNING_COUNTER_KEY,
        limit=_LIMIT,
        now=dt.datetime.now(dt.UTC),
    )
    return spent < LEARNING_DAILY_CAP


async def charge_learning_call(db: AsyncSession, *, agent: m.Agent) -> bool:
    """Take one call of the agent's daily cap; False when it is used up.
    Check and increment are one statement."""
    return await take(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        tool_key=LEARNING_COUNTER_KEY,
        limit=_LIMIT,
        now=dt.datetime.now(dt.UTC),
    )


@dataclass(frozen=True)
class _Model:
    primary: m.ModelConfig | None
    provider: str
    model: str
    local_only: bool


async def _learning_model(
    db: AsyncSession, *, agent: m.Agent, run: m.AgentRun, local_only: bool = False
) -> _Model | None:
    """The model to ask, or None when there is none the call may go to: an
    agent kept local, a run that read restricted material, or a caller
    handing over local-only material (`local_only`), without a local model."""
    local_only = (
        local_only
        or bool((run.context or {}).get("contains_restricted"))
        or await live_model_locality(db, agent) == "local"
        or await agent_dispatches_locally(db, tenant_id=agent.tenant_id, agent=agent)
    )
    primary = await fallback_model(
        db, tenant_id=agent.tenant_id, agent=agent, explicit=None, restricted=local_only
    )
    if primary is not None:
        return _Model(primary, primary.provider, primary.model, local_only)
    settings = get_settings()
    if local_only and locality_for_provider(settings.default_model_provider) != "local":
        return None
    return _Model(None, settings.default_model_provider, settings.default_model, local_only)


def _params(provider: str) -> ModelParams:
    """A short, plain answer: thinking off where the provider has a switch."""
    canonical = canonical_provider(provider) or provider.lower()
    extra = {"reasoning_effort": "none"} if canonical in _THINK_OFF_PROVIDERS else None
    return ModelParams(
        temperature=0.0, max_tokens=_MAX_TOKENS, effort="none" if extra else None, extra=extra
    )


async def ask_learning_model(
    db: AsyncSession,
    *,
    agent: m.Agent,
    run: m.AgentRun,
    messages: list[NeutralMessage],
    local_only: bool = False,
) -> CompletionResult | None:
    """One learning call about `run`, or None when it is not made or fails.

    The caller has checked `learning_allowed`. Here: a model the call may go
    to, then one unit of the daily cap, then the call, metered. A failure is
    logged by type only (a provider's message may quote the prompt). The cap
    is charged before the call and kept whatever the call does.

    `local_only`: the messages carry material only a local model may read
    (a note written on a local model) -- the call goes local or not at all."""
    choice = await _learning_model(db, agent=agent, run=run, local_only=local_only)
    if choice is None:
        logger.info("learning: no local model for agent %s; nothing asked", agent.id)
        return None
    # Taken and committed on a short session of its own: the counter row's
    # lock must not be held across the model call (`ToolUsageCounter`).
    async with tenant_session(agent.tenant_id) as own:
        charged = await charge_learning_call(own, agent=agent)
    if not charged:
        return None
    request_id = uuid.uuid4()
    try:
        result = await complete_with_fallback(
            db,
            get_model_router(),
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            primary=choice.primary,
            no_config_provider=choice.provider,
            no_config_model=choice.model,
            messages=messages,
            tools=[],
            params=_params(choice.provider),
            request_id=request_id,
            contains_restricted=choice.local_only,
        )
    except Exception as exc:
        logger.warning("learning: model call %s failed: %s", request_id, type(exc).__name__)
        return None
    try:
        async with db.begin_nested():
            await record_usage(
                db,
                tenant_id=agent.tenant_id,
                request_id=request_id,
                model=result.model,
                provider=result.provider,
                tokens_in=result.usage.tokens_in,
                tokens_out=result.usage.tokens_out,
                cache_read_tokens=result.usage.cache_read_tokens,
                cache_write_tokens=result.usage.cache_write_tokens,
                agent_id=agent.id,
                department_id=agent.department_id,
                member_id=None,
                purpose=LEARNING_PURPOSE,
            )
    except Exception:
        logger.warning("learning: could not record usage of call %s", request_id, exc_info=True)
    return result


async def agent_of(db: AsyncSession, run: m.AgentRun) -> m.Agent | None:
    """The run's agent, or None when it is gone or of another tenant."""
    agent = await db.get(m.Agent, run.agent_id)
    return agent if agent is not None and agent.tenant_id == run.tenant_id else None
