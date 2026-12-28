"""The budget and the audit of a setup read: a read of the agent's system
with its own login, outside a run, made while a rule is set up (record
fields, the record sample, the chosen field's value, a retest) -- by the
rule editor (`api.v1.agent_guardrails`) or the Copilot
(`copilot.guardrail_rules.record_fields_text`), through this one module.

Budget. The reads of one agent share `SETUP_READS_PER_WINDOW` per
`SETUP_READ_WINDOW_S`, whoever starts them (`take_setup_read`): one sliding
window in Redis (`oc8:setup_reads:{tenant_id}:{agent_id}`), shared by every
API process. When Redis cannot be reached or fails, each process falls back
to a window of its own in memory (`_take_locally`) -- still limited, never
open.

Audit. Each setup step is audited once, whatever happens in it
(`audited`): `SETUP_READ_AUDIT` for a read, `RETESTED_AUDIT` for a retest.
The resource (`read_resource`) names the agent, the step, the connection,
the tool, the read tool, the entity, the field, the example's id and the
`outcome` -- never a value of the record (D1). A refusal or an error is
audited on a session of its own, so a request or a turn that rolls back
keeps it; the step's error is never hidden by an audit failure. The actor
and the principal (or, for the Copilot, the person behind the turn as
`originating_operator`) are recorded with it.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

import redis.asyncio as redis
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.config import get_settings

logger = logging.getLogger(__name__)

#: How many setup reads one agent may start per `SETUP_READ_WINDOW_S`, across
#: every process: each reaches the far system with the agent's own login.
SETUP_READS_PER_WINDOW: Final = 20
SETUP_READ_WINDOW_S: Final = 60.0
#: The in-process fallback (`_take_locally`): above this many tracked
#: agents, those without a recent read are dropped.
_MAX_TRACKED: Final = 4096
_setup_reads: dict[uuid.UUID, deque[float]] = {}

#: The Redis sorted set of one agent's reads in the window (scores in ms).
SETUP_READS_KEY: Final = "oc8:setup_reads:{tenant_id}:{agent_id}"
#: One atomic step on the agent's set, timed by the Redis server's clock so
#: processes agree: drop the reads out of the window, count the rest, and
#: either add this read (and keep the set for one window) or return the ms
#: until the oldest leaves the window. 0 means the read is counted.
#: KEYS[1] the set; ARGV window ms, limit, a unique member.
_TAKE_SCRIPT: Final = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local window = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local first = oldest[2] and tonumber(oldest[2]) or now
  return math.max(1, first + window - now)
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], window)
return 0
"""
#: How long the budget waits on Redis before its fallback decides: much
#: shorter than the shared client's, as a setup read waits on it.
_BUDGET_REDIS_TIMEOUT_S: Final = 0.5


def _budget_client() -> redis.Redis:
    """The budget's own Redis client: `job_record.redis_client` with a short
    timeout."""
    return redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_timeout=_BUDGET_REDIS_TIMEOUT_S,
        socket_connect_timeout=_BUDGET_REDIS_TIMEOUT_S,
    )


#: The audit event of each setup read, and of each retest. Their `outcome`
#: is one of: `ok`; a refusal before any read -- `too_many_reads`,
#: `unknown_connection`, `unknown_tool`, `invalid_check_path`,
#: `field_required` (record-value without a field), `not_found`,
#: `invalid_example_id`, `no_record_condition`; a read that gave no record --
#: `read_not_allowed`, `personal_login`, `no_data_access`, `read_failed`, or
#: a `RecordUnusable` reason
#: (`id_mismatch`, `unparseable`, `entity_from_call`, ...); for record-fields
#: also `no_schema_resource`, `entity_required`, `unusable`
#: (`record_source.FieldOptionsRead`) and, from the Copilot,
#: `check_path_only` (a check path proposed without any read);
#: `internal_error` when the step failed otherwise.
SETUP_READ_AUDIT: Final = "agent.guardrail_setup_read"
RETESTED_AUDIT: Final = "agent.guardrail_rule.retested"


async def take_setup_read(*, tenant_id: uuid.UUID, agent_id: uuid.UUID) -> int | None:
    """Count one setup read for the agent; when its budget for the window
    is used up, count nothing and return how many seconds to wait (at least
    1)."""
    key = SETUP_READS_KEY.format(tenant_id=tenant_id, agent_id=agent_id)
    return await take_within(
        key,
        _setup_reads,
        agent_id,
        name="setup-read",
        most=SETUP_READS_PER_WINDOW,
        window_s=SETUP_READ_WINDOW_S,
    )


async def take_within(
    key: str,
    here: dict[uuid.UUID, deque[float]],
    whose: uuid.UUID,
    *,
    name: str,
    most: int,
    window_s: float,
) -> int | None:
    """Count one of the `most` that `whose` budget has in a sliding window, or
    return the seconds to wait. Shared by every process through Redis (`key`);
    without Redis, this process's own window decides (`here`)."""
    window_ms = max(1, math.ceil(window_s * 1000))
    try:
        client = _budget_client()
        try:
            # EVALSHA, loading the script on a NOSCRIPT reply.
            take = client.register_script(_TAKE_SCRIPT)
            wait_ms = int(await take(keys=[key], args=[window_ms, most, uuid.uuid4().hex]))
        finally:
            await client.aclose()
    except Exception:
        logger.warning(
            "%s budget: Redis unavailable; counting in this process only",
            name,
            exc_info=True,
        )
        return _take_locally(here, whose, most, window_s)
    if wait_ms <= 0:
        return None
    return max(1, math.ceil(wait_ms / 1000))


async def forget_taken(key: str, here: dict[uuid.UUID, deque[float]], whose: uuid.UUID) -> None:
    """As if nothing had been taken of this budget (`take_within`)."""
    here.pop(whose, None)
    try:
        client = _budget_client()
        try:
            await client.delete(key)
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("a budget was not given back: %s", type(exc).__name__)


@asynccontextmanager
async def at_once(key: str, *, name: str, most: int, lasts_s: float) -> AsyncIterator[bool]:
    """Take one of the `most` places of `key` for as long as this is entered; False: all
    are taken. Shared by every process. A place that nobody gives back, as after a crash,
    is free again after `lasts_s`. Without Redis there is no limit."""
    place = uuid.uuid4().hex
    try:
        client = _budget_client()
        try:
            take = client.register_script(_TAKE_SCRIPT)
            window_ms = max(1, math.ceil(lasts_s * 1000))
            taken = int(await take(keys=[key], args=[window_ms, most, place])) <= 0
        finally:
            await client.aclose()
    except Exception as exc:
        logger.warning("%s: Redis unavailable, no limit: %s", name, type(exc).__name__)
        yield True
        return
    try:
        yield taken
    finally:
        if taken:
            # Also when the request was given up.
            await asyncio.shield(asyncio.ensure_future(_give_back_quietly(key, place, name)))


async def _give_back_quietly(key: str, place: str, name: str) -> None:
    try:
        await _give_back(key, place)
    except Exception as exc:
        logger.warning("%s: a place was not given back: %s", name, type(exc).__name__)


async def _give_back(key: str, place: str) -> None:
    client = _budget_client()
    try:
        await client.zrem(key, place)
    finally:
        await client.aclose()


def _take_locally(
    here: dict[uuid.UUID, deque[float]], whose: uuid.UUID, most: int, window_s: float
) -> int | None:
    """`take_within` in this process's memory alone: the fallback when
    Redis fails."""
    now = time.monotonic()
    if len(here) > _MAX_TRACKED:
        for key in [k for k, q in here.items() if not q or now - q[-1] >= window_s]:
            del here[key]
    reads = here.setdefault(whose, deque())
    while reads and now - reads[0] >= window_s:
        reads.popleft()
    if len(reads) >= most:
        oldest = reads[0] if reads else now
        return max(1, math.ceil(window_s - (now - oldest)))
    reads.append(now)
    return None


def read_resource(agent: m.Agent, endpoint: str, connection: str, **more: Any) -> dict[str, Any]:
    """A setup read's audit resource; the read tool, the entity, the field
    and the outcome are filled in as they become known."""
    return {
        "agent_id": str(agent.id),
        "endpoint": endpoint,
        "connection": connection,
        "tool": None,
        "read_tool": None,
        "entity": None,
        "field": None,
        "outcome": None,
        **more,
    }


@dataclass(frozen=True)
class SetupActor:
    """Who a setup step is audited for: the actor, and the principal of the
    request or the person behind the Copilot's turn."""

    actor_type: str
    actor_id: uuid.UUID | None
    principal: Principal | None = None
    originating_operator: str | None = None


async def audit_setup_step(
    actor: SetupActor,
    agent: m.Agent,
    action: str,
    resource: dict[str, Any],
    *,
    db: AsyncSession | None = None,
) -> None:
    """One audit event of a setup step; without `db` on a session of its
    own, so it is kept although the caller's transaction rolls back."""
    if db is not None:
        await append_event(
            db,
            tenant_id=agent.tenant_id,
            actor_type=actor.actor_type,
            actor_id=actor.actor_id,
            category="authz",
            action=action,
            resource=resource,
            principal=actor.principal,
            originating_operator=actor.originating_operator,
        )
        return
    from oc8.db.session import tenant_session

    async with tenant_session(agent.tenant_id) as own:
        await audit_setup_step(actor, agent, action, resource, db=own)


def _internal_error(_exc: Exception) -> str:
    return "internal_error"


@asynccontextmanager
async def audited(
    actor: SetupActor,
    agent: m.Agent,
    action: str,
    resource: dict[str, Any],
    *,
    ok_db: AsyncSession | None = None,
    outcome_of: Callable[[Exception], str] = _internal_error,
) -> AsyncIterator[dict[str, Any]]:
    """Audit the whole body of a setup step once, whatever happens in it:
    `resource["outcome"]` as the body set it, else `ok`, or for an error
    `outcome_of(exc)` (`internal_error` by default). An error is audited on
    a session of its own and an audit failure then never hides it; a
    success is audited on `ok_db` when given (its transaction), else on a
    session of its own, and is not answered without its audit."""
    resource.setdefault("outcome", None)
    try:
        yield resource
    except Exception as exc:
        if resource["outcome"] is None:
            resource["outcome"] = outcome_of(exc)
        try:
            await audit_setup_step(actor, agent, action, resource)
        except Exception as audit_exc:
            logger.warning("guardrails: a setup step's audit failed: %s", type(audit_exc).__name__)
        raise
    if resource["outcome"] is None:
        resource["outcome"] = "ok"
    await audit_setup_step(actor, agent, action, resource, db=ok_db)
