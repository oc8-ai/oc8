"""An approved call whose system was renamed or removed since its card was raised, or, for
Oscar, blocked by an administrator.

Rules, frames and routes know a system by its name, so the call can no longer
be made, and a new card for it could never be either. Every tool gate asks here
once it decided a call (`told_of_changed_system`)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.repo import (
    HELD_ON_NAME,
    SYSTEM_CHANGED,
    load_for_actor,
    note_system_changed,
)
from oc8.authz.pdp import Decision, Effect
from oc8.authz.scope import AgentActor, DecisionActor, scope_for_member
from oc8.ids import uuid_or_none
from oc8.runtime.approval_resume import UNRESOLVED, Decisions, HeldCall, live_decisions
from oc8.runtime.person import claimed_role
from oc8.runtime.run_context import merge_context

#: What the model is told. It names no system: the run may be read by others.
SYSTEM_CHANGED_TEXT: Final = (
    "This action was approved, but the system it was approved for has been renamed or "
    "removed since. Nothing was sent. Do not retry it and do not ask for approval again: "
    "tell the person that the task has to be started again."
)


async def told_of_changed_system(
    db: AsyncSession,
    *,
    run: m.AgentRun | None,
    decisions: Decisions | None,
    call: HeldCall,
    decision: Decision,
    ctx: dict[str, Any] | None = None,
) -> Decision:
    """`decision`, or the refusal of a call a person approved for a system that
    has another name now or is gone. The card says so too, and the run, unless
    who asks may not see the card: they are told what any refused call is.

    A call that goes to that very system, under rules that name it anew, runs
    on its approval. `ctx`: a copy of the run's context the caller writes back."""
    if run is None or decisions is None:
        return decision
    if decision.effect is Effect.ALLOW and call.connection_id != UNRESOLVED:
        return decision
    for entry in decisions.open_on_its_system(call):
        if not await _changed(db, run, entry):
            continue
        card_id = uuid_or_none(entry.get("approval_id"))
        if card_id is not None:
            noted = await _note(db, run, card_id)
            if ctx is not None:
                ctx.update(noted)
        if card_id is None or not await _may_be_told(db, run, card_id):
            from oc8.data_rights.decide import no_access_text

            return Decision(Effect.DENY, no_access_text())
        return Decision(Effect.DENY, SYSTEM_CHANGED_TEXT)
    return decision


async def note_unmade_calls(db: AsyncSession, run: m.AgentRun) -> None:
    """For a run that ends before it makes a call, as its system is gone: what
    `told_of_changed_system` notes, of every approved call it still had."""
    decisions = await live_decisions(
        db, context=run.context, tenant_id=run.tenant_id, task_id=run.task_id
    )
    for entry in [decisions.entries[key] for key in decisions.open]:
        card_id = uuid_or_none(entry.get("approval_id"))
        if card_id is not None and await _changed(db, run, entry):
            await _note(db, run, card_id)


async def shown_on_run(db: AsyncSession, run: m.AgentRun, *, actor: DecisionActor) -> bool:
    """Whether to tell `actor`, who reads the run, that an approved call of it
    was not made for this reason: only of a card they may see."""
    cards = (run.context or {}).get(SYSTEM_CHANGED)
    for raw in cards if isinstance(cards, list) else []:
        card_id = uuid_or_none(raw)
        if card_id is not None and await load_for_actor(db, card_id, actor=actor) is not None:
            return True
    return False


async def _changed(db: AsyncSession, run: m.AgentRun, entry: Mapping[str, Any]) -> bool:
    """Whether the system of the approval is gone or has another name than its
    card was raised under. A card from before that was kept tells only the first.
    One that is blocked is gone for Oscar, whatever login the call was to run on."""
    from oc8.connections.blocked import blocked_systems
    from oc8.connections.tool_connection import replacement_of

    held_on = uuid_or_none(entry.get("connection_id"))
    if held_on is None:
        return False
    now = await replacement_of(db, held_on)
    if now is None or now.name != entry.get(HELD_ON_NAME, now.name):
        return True
    if now.name not in await blocked_systems(db, run.tenant_id):
        return False
    agent = await db.get(m.Agent, run.agent_id)
    return agent is not None and agent.is_tenant_assistant


async def _note(db: AsyncSession, run: m.AgentRun, card_id: uuid.UUID) -> dict[str, Any]:
    """Note it on the card and on the run, which names the card: `shown_on_run`
    asks of each reader whether they may see that. What the run's context got."""
    from oc8.approvals.service import publish_updated

    card = await note_system_changed(db, tenant_id=run.tenant_id, approval_id=card_id)
    if card is not None:
        await publish_updated(db, card, after_commit=True)
    known = (run.context or {}).get(SYSTEM_CHANGED)
    cards = [each for each in known if each != str(card_id)] if isinstance(known, list) else []
    noted = {SYSTEM_CHANGED: [*cards, str(card_id)]}
    await merge_context(db, run, noted)
    return noted


async def _may_be_told(db: AsyncSession, run: m.AgentRun, card_id: uuid.UUID) -> bool:
    """Whether who the run answers to may see the card. Work nobody asked for
    is read in the organisation, by whoever may see the run."""
    from oc8.data_rights.asker import resolve_asker

    asker = await resolve_asker(db, run)
    if asker.member_id is None:
        return asker.kind == "automatic"
    member = await db.get(m.OrgMember, asker.member_id)
    if member is None:
        return False
    token_role = await claimed_role(db, run, member.id)
    scope = await scope_for_member(db, member, token_role=token_role)
    card = await load_for_actor(db, card_id, actor=AgentActor(member=member, scope=scope))
    return card is not None
