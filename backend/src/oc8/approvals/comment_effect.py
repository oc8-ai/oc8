"""What a decider's comment on a card does to the work behind it, said before
they write it: in somebody else's work their own words end that person's part
(R61, R62), and it goes on without the person's account.

Asked with the very functions that do it once the card is decided, so the line
in the inbox cannot say something else than what happens."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.data_rights.asker import load_chats_and_triggers, words_end_account
from oc8.db.lists import one_of
from oc8.db.once import each_query_once
from oc8.ids import uuid_or_none
from oc8.models.ops import ApprovalRequest
from oc8.models.run import AgentRun

#: `any`: whichever way they decide. `reject`: only a rejection carries it on.
CommentEffect = Literal["any", "reject"]


async def comment_ends_account(
    db: AsyncSession, approval: ApprovalRequest, member_id: uuid.UUID | None
) -> CommentEffect | None:
    """When a comment `member_id` writes on `approval` takes the account of the
    person the work is for away from it; None: never, or there is none left."""
    # Imported here: all three reach back into the approval modules.
    from oc8.agent.decision_followup import instruction_withholds_person
    from oc8.collab.flow_approval_stage import FLOW_APPROVAL, rejection_ends_account
    from oc8.runtime.approval_resume import run_of_approval

    if approval.action_type == FLOW_APPROVAL:
        return "reject" if await rejection_ends_account(db, approval, member_id) else None
    if approval.action_type == "decision":
        return "any" if await instruction_withholds_person(db, approval, member_id) else None
    if approval.action_type != "tool_send":
        return None
    run = await run_of_approval(db, approval)
    if run is None or not await words_end_account(db, run, member_id):
        return None
    return "any"


async def comments_that_end_accounts(
    db: AsyncSession, approvals: Sequence[ApprovalRequest], member_id: uuid.UUID
) -> dict[uuid.UUID, CommentEffect]:
    """`comment_ends_account` for a page of cards; only open ones take a comment."""
    pending = [a for a in approvals if a.status == "pending"]
    named = {uuid_or_none((a.payload or {}).get("run_id")) for a in pending} - {None}
    found = {}
    with each_query_once(db):
        # Read together first: each card then finds its run in the session.
        if named:
            runs = await db.scalars(select(AgentRun).where(one_of(AgentRun.id, named)))
            await load_chats_and_triggers(db, runs)
        for approval in pending:
            effect = await comment_ends_account(db, approval, member_id)
            if effect is not None:
                found[approval.id] = effect
    return found
