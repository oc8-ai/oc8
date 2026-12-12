"""Usage recording.

Records are keyed by ``request_id`` and inserted with ON CONFLICT DO NOTHING so
at-least-once producers (the Model Router) never double-count. The table grants
no UPDATE/DELETE to the runtime role (migration 0001), so records are immutable.

Cost is deliberately NOT computed here (see the 2026-08-19 Cost Center design
spec, Part A): this function runs on the completion hot path, and pricing now
lives in a DB-backed, versioned table that a hot-path write must never query.
Cost is computed lazily, only when a report is rendered (metering/pricing.py's
price_as_of, called from api/v1/feed.py).

A deployment may weight a model's tokens (`oc8.metering.weights`): the
record's `tokens_in`/`tokens_out` are then what the limits count, and the
provider's own counts are kept in `raw_tokens_in`/`raw_tokens_out` for cost.
The weight is one dictionary lookup -- nothing is queried here for it either.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid

from sqlalchemy import ColumnElement, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.acting import resolve_acting_person
from oc8.metering.weights import (
    get_model_token_weight,
    highest_model_token_weight,
    weighted_tokens,
)
from oc8.models.ops import TokenUsageRecord
from oc8.observability import record_token_usage

logger = logging.getLogger(__name__)

#: `oc8.modelrouter.auto_router.AUTO_PROVIDER`, as a literal: the model router
#: imports this package, so importing it back here would be a cycle.
_AUTO_PROVIDER = "auto"


def raw_tokens_in() -> ColumnElement[int]:
    """The provider's own prompt count of a usage record, for cost: the
    counted `tokens_in` unless a token weight changed it."""
    return func.coalesce(TokenUsageRecord.raw_tokens_in, TokenUsageRecord.tokens_in)


def raw_tokens_out() -> ColumnElement[int]:
    """The provider's own completion count of a usage record; see
    `raw_tokens_in`."""
    return func.coalesce(TokenUsageRecord.raw_tokens_out, TokenUsageRecord.tokens_out)


async def record_usage(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    request_id: uuid.UUID,
    model: str,
    provider: str,
    tokens_in: int,
    tokens_out: int,
    agent_id: uuid.UUID | None = None,
    department_id: uuid.UUID | None = None,
    platform_units: int = 0,
    skill_id: uuid.UUID | None = None,
    skill_version_id: uuid.UUID | None = None,
    creator_id: uuid.UUID | None = None,
    cache_hit: bool = False,
    saved_tokens_in: int = 0,
    saved_tokens_out: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    member_id: uuid.UUID | None = None,
    ts: dt.datetime | None = None,
    purpose: str | None = None,
) -> None:
    """Append one usage row. `ts` defaults to the database's now(); a caller
    passes one only to book a row on the day of an earlier one (a speech
    settlement lands on its reservation's day). `purpose` labels a call oc8
    made beside a run (``"learning"``); None for an ordinary call."""
    # `tokens_in`/`tokens_out` are what the limits count; the provider's own
    # counts are kept beside them only when a weight made the two differ.
    weight = get_model_token_weight(model)
    if provider == _AUTO_PROVIDER:
        # Auto is resolved to a tier's model before any call, so this is a
        # caller's mistake -- and which model answered is unknown. Counting it
        # once would let a heavy model through at the weight of a light one.
        weight = max(weight, highest_model_token_weight())
        if weight != 1.0:
            logger.warning(
                "usage booked on the Auto model itself, counted at the highest token "
                "weight %s: tenant %s agent %s request %s",
                weight,
                tenant_id,
                agent_id,
                request_id,
            )
    weighted = weight != 1.0
    stmt = (
        pg_insert(TokenUsageRecord)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            request_id=request_id,
            model=model,
            provider=provider,
            tokens_in=weighted_tokens(tokens_in, weight),
            tokens_out=weighted_tokens(tokens_out, weight),
            raw_tokens_in=tokens_in if weighted else None,
            raw_tokens_out=tokens_out if weighted else None,
            agent_id=agent_id,
            department_id=department_id,
            platform_units=platform_units,
            skill_id=skill_id,
            skill_version_id=skill_version_id,
            creator_id=creator_id,
            cache_hit=cache_hit,
            saved_tokens_in=saved_tokens_in,
            saved_tokens_out=saved_tokens_out,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            member_id=member_id,
            purpose=purpose,
        )
        .values(**({"ts": ts} if ts is not None else {}))
        .on_conflict_do_nothing(index_elements=["request_id"])
    )
    await session.execute(stmt)
    record_token_usage(
        provider=provider,
        model=model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )


async def usage_member_id(session: AsyncSession, run: m.AgentRun | None) -> uuid.UUID | None:
    """The member a run's token usage is attributed to: the person it acts for
    (`resolve_acting_person`), or None.

    Resolved by the caller once per run or request, never inside
    `record_usage` (a single INSERT on the hot path). Attribution is
    best-effort: a failed lookup leaves the usage unattributed instead of
    failing the model call or the bill, and runs in a savepoint so the
    caller's transaction stays usable. Only the lookup is guarded: the
    caller's pending writes flush first, outside it, so a broken one raises
    here instead of passing for "no person"."""
    if run is None:
        return None
    await session.flush()
    savepoint = await session.begin_nested()
    try:
        member_id = (await resolve_acting_person(session, run)).member_id
    except Exception:
        await savepoint.rollback()
        logger.warning(
            "usage: could not resolve the acting person for run %s", run.id, exc_info=True
        )
        return None
    await savepoint.commit()
    return member_id
