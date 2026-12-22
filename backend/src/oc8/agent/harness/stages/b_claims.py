"""B6 -- claim a named record before changing it."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agent.claims import claim_records, refusal


async def claim_write(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None,
    agent_id: uuid.UUID,
    identity: tuple[str, str] | None = None,
    identities: Sequence[tuple[str, str]] = (),
    label: str,
) -> str | None:
    """Claim this write's record, returning the holder refusal on conflict.
    `identities`: every record of a call that changes several, claimed all or
    none; the refusal then names the one somebody else holds."""
    named = [*identities, *([identity] if identity is not None else [])]
    if run_id is None or not named:
        return None
    taken = await claim_records(
        db, tenant_id=tenant_id, identities=named, run_id=run_id, agent_id=agent_id
    )
    if taken is None:
        return None
    (entity, ref), holder = taken
    return refusal((label if len(named) == 1 else "") or f"{entity} {ref}", holder)
