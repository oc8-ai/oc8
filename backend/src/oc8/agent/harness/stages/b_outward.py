"""B8 -- one outward message per recipient per task (spec §5 B8).

The check runs BEFORE the call, not after: the point is that the recipient is
not reached twice, and a check that ran afterwards could only report it. The
logic lives in `oc8.agent.outward`; this module is the call site both
runtimes used to carry inline, moved here unchanged.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agent.outward import (
    delivery_refusal,
    outward_target,
    remember_delivery,
)
from oc8.data_rights.decide import Reader
from oc8.modelrouter import ToolCall


@dataclass(frozen=True)
class OutwardCheck:
    #: The recipient this call reaches; None when the tool reaches nobody.
    target: str | None
    #: The refusal to hand the model instead of calling, when the recipient was
    #: already reached in this task. None -> go ahead.
    refusal: str | None


async def check_outward(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID | None,
    tc: ToolCall,
    focus_spec: dict[str, Any] | None,
    outward_tools: list[str] | None,
    reader: Reader,
    connection_id: uuid.UUID | None,
    skip_spec: dict[str, Any] | None = None,
    approved: bool = False,
) -> OutwardCheck:
    """`approved`: a person approved this very call through its card. That is
    the person's decision, and the guard -- which stops unattended repeats --
    does not refuse it; the delivery is still remembered (E2E N1)."""
    target = outward_target(tc.name, tc.arguments, focus_spec, outward_tools, skip_spec=skip_spec)
    if target is None or approved:
        return OutwardCheck(target=target, refusal=None)
    # Unattended, to recipients nobody could read: refused even without a
    # task, and on the first send (security scan, fail closed).
    refusal = await delivery_refusal(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        target=target,
        reader=reader,
        connection_id=connection_id,
    )
    return OutwardCheck(target=target, refusal=refusal)


async def remember_outward(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID | None,
    target: str | None,
    output: str,
    connection_id: uuid.UUID | None,
    account: uuid.UUID | None = None,
) -> None:
    """Record a delivery -- only a successful one; a failed send did not reach
    anybody and must stay retryable."""
    if target is None or task_id is None or output.startswith("ERROR:"):
        return
    await remember_delivery(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        target=target,
        account=account,
        connection_id=connection_id,
    )
