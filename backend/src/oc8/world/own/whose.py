"""Whose own appointments, mails and chats a run may read: decided here alone, for the
offer of the tool, for its call and for the sight the reader takes."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker


async def whose_own(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, asker: Asker
) -> uuid.UUID | None:
    """The member who asks, or None: it is not Oscar who works, or not in a conversation
    of theirs (a turn they wrote, his waking up after it). So no work that was handed on,
    none on a schedule, and no follow-up, when nobody is there."""
    # Deferred: both reach modules that import the map.
    from oc8.connections.login import asker_with_own_login
    from oc8.copilot.privacy import run_member

    if not agent.is_tenant_assistant or run.agent_id != agent.id or run.source != "chat":
        return None
    member_id = asker.member_id if asker.kind == "person" else None
    if member_id is None or await run_member(db, run) != member_id:
        return None
    if await follows_up(db, run):
        return None
    return member_id if await asker_with_own_login(db, run, asker) == member_id else None


async def follows_up(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether `run`, or one it goes on from, is a follow-up."""
    from oc8.connections.causal import causal_ancestors

    return _is_follow_up(run) or any(
        [_is_follow_up(one) async for one in causal_ancestors(db, run)]
    )


def _is_follow_up(run: m.AgentRun) -> bool:
    return isinstance((run.context or {}).get("followup"), dict)


__all__ = ["follows_up", "whose_own"]
