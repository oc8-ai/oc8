"""B7 -- bound how many distinct records one run may change."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agent.blast_radius import new_records, records_per_run, records_touched, refusal


async def check_blast_radius(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None,
    frame: dict[str, Any] | None,
    identity: tuple[str, str] | None = None,
    identities: Sequence[tuple[str, str]] = (),
) -> str | None:
    """Return the B7 refusal, or ``None`` when this write stays in bounds.
    `identities`: every record of a call that changes several."""
    named = [*identities, *([identity] if identity is not None else [])]
    if run_id is None or not named:
        return None
    new = await new_records(db, tenant_id=tenant_id, run_id=run_id, identities=named)
    if not new:
        return None

    limit = records_per_run(frame)
    touched = await records_touched(db, tenant_id=tenant_id, run_id=run_id)
    if limit and touched + len(new) > limit:
        return refusal(touched, limit, more=len(new))
    return None
