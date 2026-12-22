"""How much one run may change, whatever it has been talked into.

A ticket body is written by a stranger and lands in the model's context beside
oc8's own instructions. There is no reliable way to tell an instruction from a
quoted one, and pattern-matching for "ignore your instructions" is evaded in a
sentence while catching real customers who write "please ignore my last mail".

So the question is not how to detect the attack. It is how to survive being
fooled -- which is also the only defence that holds against the attack nobody
has thought of yet. The frame already bounds WHAT an agent may do. This bounds
HOW MUCH: a run may change a handful of records, not the whole queue.

That turns "close every ticket" into "one ticket mishandled, then a stop and a
human who has been told". The counter costs nothing extra: the records a run
holds a claim on ARE the records it has changed, so the claims are the ledger.

It is the missing sibling of the budgets that already exist for tokens and
money (metering/budget.py). Those cap what a run may SPEND; nothing capped what
it may DO.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

#: Records one run may change when the department says nothing. Deliberately
#: enforced by DEFAULT rather than opt-in: a limit nobody switched on protects
#: nobody. Five is generous for the work these agents do -- a support run
#: touches its ticket and perhaps one issue -- and small enough that a run
#: marching through a queue hits it almost immediately.
DEFAULT_RECORDS_PER_RUN = 5

#: What a department has in its frame to widen or lift it: set on the
#: department (`PUT /departments/{id}/limits`), or shipped with its template:
#:
#:     [plugin.department_template.frame.limits]
#:     records_per_run = 20   # 0 means no limit
LIMITS_KEY = "limits"
RECORDS_PER_RUN = "records_per_run"

#: Where a person changes it: the label of the field on the department's page.
#: Said early in each text, because the run log keeps only its beginning.
WHERE_IT_IS_SET = 'The limit is set on the department\'s page, under "Records one run may change".'


def own_records_per_run(frame: Mapping[str, Any] | None) -> int | None:
    """The ceiling the department has set itself (0: none), or None when it
    has not set one and the default holds. So it does for a damaged value,
    which must never read as "no limit"."""
    limits = (frame or {}).get(LIMITS_KEY)
    value = limits.get(RECORDS_PER_RUN) if isinstance(limits, dict) else None
    # `type`, not `isinstance`: false is an int too.
    return value if type(value) is int and value >= 0 else None


def records_per_run(frame: Mapping[str, Any] | None) -> int:
    """The ceiling for this department. 0 means no ceiling."""
    own = own_records_per_run(frame)
    return DEFAULT_RECORDS_PER_RUN if own is None else own


def with_records_per_run(frame: Mapping[str, Any] | None, value: int | None) -> dict[str, Any]:
    """`frame` with this ceiling (None: the default again), all else as it is."""
    out = dict(frame or {})
    stored = out.pop(LIMITS_KEY, None)
    limits = dict(stored) if isinstance(stored, dict) else {}
    limits.pop(RECORDS_PER_RUN, None)
    if value is not None:
        limits[RECORDS_PER_RUN] = value
    return {**out, LIMITS_KEY: limits} if limits else out


async def records_touched(db: AsyncSession, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
    """How many distinct records this run has already changed."""
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(m.RecordClaim)
                .where(
                    m.RecordClaim.tenant_id == tenant_id,
                    m.RecordClaim.run_id == run_id,
                )
            )
        ).scalar_one()
    )


def refusal(touched: int, limit: int, *, more: int = 1) -> str:
    """What the model is told. Names the cause, not just the rule.

    A model that has been steered into a sweep will otherwise read a bare denial
    as a broken tool and keep trying. Telling it what happened is also the only
    honest thing to do: it may not have done anything wrong.

    `more`: how many records the refused call would have added. One that is
    only too big while the run still has room may be made smaller.
    """
    if touched < limit:
        return (
            f"ERROR: this one call would change {more} records, and one run may change "
            f"{limit} (this run has changed {touched}). Nothing was changed. "
            f"{WHERE_IT_IS_SET} If the task "
            f"really covers them, change at most {limit - touched} more in this run and say "
            f"in your result which records are left."
        )
    return (
        f"ERROR: this run has already changed {touched} records, which is the "
        f"limit of {limit} for a single run. {WHERE_IT_IS_SET} No further changes will be made and "
        f"the run ends here. A colleague has been asked to look at it. If this "
        f"work is legitimate, they can let it continue -- do not try to work "
        f"around the limit."
    )


async def new_records(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    identities: Sequence[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Those of `identities` this run has not changed yet."""
    from oc8.agent.claims import held_by_run

    return [
        (entity, ref)
        for entity, ref in dict.fromkeys(identities)
        if not await held_by_run(
            db, tenant_id=tenant_id, entity=entity, record_ref=ref, run_id=run_id
        )
    ]


def alarm(agent_name: str, touched: int, limit: int, entity: str, ref: str) -> str:
    return (
        f"{agent_name} changed {touched} records in a single run and was stopped "
        f"at the limit of {limit}. The refused action was on {entity} {ref}. "
        f"An agent that sweeps through a queue when it normally handles one item "
        f"has usually been told to by something it read. Check what it changed "
        f"before letting it continue. {WHERE_IT_IS_SET}"
    )
