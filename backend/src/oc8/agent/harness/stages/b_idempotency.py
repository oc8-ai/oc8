"""B9 -- replay-safety for writes (spec §5 B9).

A restarted task replaying the same write gets the first result rather than
acting twice. Reads are exempt on purpose: deduplicating a search would hide
the very changes the agent is meant to observe. Only a successful side effect
is recorded; recording a failure would answer a legitimate retry with the old
error forever. Tools that declare ``idempotentHint`` are exempt because their
own contract already makes repeated calls safe.
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agent.tool_idempotency import record_invocation, replayed_result
from oc8.data_rights.decide import Reader
from oc8.modelrouter import ToolCall


async def replay_for(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID | None,
    tc: ToolCall,
    writes: bool,
    reader: Reader,
    connection_id: uuid.UUID | None,
    idempotent: bool = False,
    approval: str | None = None,
) -> str | None:
    if not writes or idempotent or task_id is None:
        return None
    return await replayed_result(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        tool=tc.name,
        arguments=tc.arguments,
        reader=reader,
        connection_id=connection_id,
        approval=approval,
    )


async def record_for(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID | None,
    tc: ToolCall,
    writes: bool,
    output: str,
    connection_id: uuid.UUID | None,
    idempotent: bool = False,
    account: uuid.UUID | None = None,
    approval: str | None = None,
) -> None:
    if not writes or idempotent or task_id is None or output.startswith("ERROR:"):
        return
    await record_invocation(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        tool=tc.name,
        arguments=tc.arguments,
        result=output,
        account=account,
        connection_id=connection_id,
        approval=approval,
    )
