"""Creating a batch from code: a flow's for-each stage runs its items as a
batch that has no uploaded file. The upload route builds its batch from the
file it receives; this one starts complete (instruction and result columns
set), so the driver can start it at once."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.driver import _check_complete
from oc8.batches.template import ResultColumn


def _stored(col: ResultColumn) -> dict[str, Any]:
    """A result column as a batch stores it (as the batch's edit route does)."""
    return {
        "name": col.name,
        "description": col.description,
        "type": col.type,
        **({"options": list(col.options)} if col.options else {}),
    }


async def create_batch(
    db: AsyncSession,
    *,
    agent: m.Agent,
    created_by: uuid.UUID,
    name: str,
    instruction: str,
    columns: list[str],
    rows: list[dict[str, str]],
    result_columns: list[ResultColumn],
    token_cap: int,
    flow_run_id: uuid.UUID | None = None,
    flow_stage_id: str | None = None,
) -> m.AgentBatch:
    """A draft batch of `rows` (numbered in order) for `agent`, acting as
    `created_by`. Raises `BatchIncomplete` when the driver could not start
    it. Flushes, never commits: the caller's transaction decides."""
    batch = m.AgentBatch(
        id=uuid.uuid4(),
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        created_by=created_by,
        name=name,
        status="draft",
        instruction=instruction,
        columns=list(columns),
        result_columns=[_stored(c) for c in result_columns],
        token_cap=token_cap,
        row_count=len(rows),
        flow_run_id=flow_run_id,
        flow_stage_id=flow_stage_id,
    )
    _check_complete(batch)
    db.add(batch)
    await db.flush()
    db.add_all(
        [
            m.AgentBatchRow(tenant_id=agent.tenant_id, batch_id=batch.id, row_index=i, input=row)
            for i, row in enumerate(rows)
        ]
    )
    await db.flush()
    return batch
