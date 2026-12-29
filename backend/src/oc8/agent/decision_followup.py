"""Turn a human's decision into work the agent performs.

The agent that raised the decision did not wait for it -- see
`control_tools.REQUEST_DECISION` -- so nothing is sitting there to hand it to.
Without this the inbox would be a dead end: the operator clicks, the row says
"approved", and the customer waits forever.

The decision therefore becomes a fresh run through the ordinary intake path, the
same one a cron trigger or an operator uses. That has a consequence worth
stating: the new run starts a NEW conversation and remembers nothing, so the
instruction has to carry its own context. Hence the original question and basis
travel with it, not just "approved".
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.access import lent_account
from oc8.connections.acting import (
    NO_ACTING_PERSON,
    ActingPerson,
    carried_person,
    resolve_acting_person,
)
from oc8.connections.causal import DECISION_OF_KEY
from oc8.copilot.privacy import oscar_run_members
from oc8.data_rights.asker import asker_after_words, asker_stamp, resolve_asker
from oc8.data_rights.private_work import PRIVATE_WORDS_KEY
from oc8.data_rights.touched import COLLEAGUES_KEY
from oc8.runtime.intake import enqueue_run
from oc8.runtime.person import (
    FOR_MEMBER,
    FOR_PERSON,
    SEVERAL_PEOPLE,
    SIGN_IN_ROLE_ENDED,
    Whose,
    present,
    whose_run,
)
from oc8.tenants.activity import TenantInactive

logger = logging.getLogger(__name__)


class UnknownOption(ValueError):
    """The chosen option is not one the agent offered."""


def option_labels(approval: m.ApprovalRequest) -> dict[str, dict[str, Any]]:
    raw = (approval.payload or {}).get("options") or []
    return {str(o["key"]): o for o in raw if isinstance(o, dict) and o.get("key")}


_CARRY_IT_OUT = "A person has made a decision you asked for. Carry it out now."


def board_title(task_text: str) -> str:
    """What the boards call a task with this text: its beginning. Not of one
    `instruction_for` wrote, which quotes the card: that is not for everybody
    who sees the board."""
    if task_text.startswith(_CARRY_IT_OUT):
        return "Carry out a decision"
    return task_text[:200]


def instruction_for(approval: m.ApprovalRequest, *, decision: str, reason: str) -> str:
    """What the agent is told to do now.

    Written as an instruction, not as a record: the agent reads this cold, with
    no memory of having asked.
    """
    lines = [
        _CARRY_IT_OUT,
        "",
        f"YOUR QUESTION WAS: {approval.title}",
    ]
    if approval.detail:
        lines += ["", f"WHAT IT WAS ABOUT: {approval.detail}"]

    chosen = option_labels(approval).get(approval.decision_option or "")
    if decision == "reject":
        lines += ["", "DECISION: REJECTED — do NOT carry out the proposed action."]
    elif chosen is not None:
        detail = f" ({chosen['detail']})" if chosen.get("detail") else ""
        lines += ["", f"DECISION: {chosen['label']}{detail}"]
    else:
        lines += ["", "DECISION: APPROVED."]
    if reason:
        # Last, so it overrides a chosen option it contradicts: a human who
        # writes an instruction means it more than a button they also pressed.
        lines += ["", f"THE PERSON'S INSTRUCTION (overrides everything else): {reason}"]

    lines += [
        "",
        "Carry out exactly that, then inform the customer in the chatter. "
        "Do not repeat steps you had already completed back then.",
    ]
    return "\n".join(lines)


def _person_of_decision(approval: m.ApprovalRequest) -> dict[str, Any]:
    """Whose work the follow-up continues (Ruling 18): a decision requested
    from a person's run carries their `for_person`, which grants nothing but
    keeps the run off everyone's Live timeline as an autonomous one. The name
    only: `_whose_work` adds the id."""
    person = (approval.payload or {}).get(FOR_PERSON)
    return {FOR_PERSON: str(person)} if present(person) else {}


def _whose_work(approval: m.ApprovalRequest, asking: m.AgentRun, whose: Whose) -> dict[str, Any]:
    """Whose the follow-up is by member id, told by the run that asked, when that
    run named somebody (`_person_of_decision`) or was a chat's: the follow-up
    names no chat. A chat's run that is nobody's by now says it is somebody's,
    or the follow-up would pass for the agent's own."""
    named = bool(_person_of_decision(approval))
    of_chat = present((asking.context or {}).get("chat_session_id"))
    if not named and not of_chat:
        return {}
    if whose.member_id is not None:
        return {FOR_MEMBER: str(whose.member_id)}
    return {} if named else {FOR_PERSON: SEVERAL_PEOPLE}


async def _asking_run(db: AsyncSession, approval: m.ApprovalRequest) -> m.AgentRun | None:
    raw = (approval.payload or {}).get("run_id")
    try:
        asking = await db.get(m.AgentRun, uuid.UUID(str(raw))) if raw else None
    except ValueError:
        return None
    return asking if asking is not None and asking.tenant_id == approval.tenant_id else None


def _somebody_elses(acting: ActingPerson, author: uuid.UUID | None) -> bool:
    """Whether an instruction `author` writes would run under the account of
    somebody else."""
    return acting.member_id is not None and author != acting.member_id


async def instruction_withholds_person(
    db: AsyncSession, approval: m.ApprovalRequest, author: uuid.UUID | None
) -> bool:
    """Whether the follow-up of `approval` would lose the account the asking run
    may use because `author` wrote an instruction (`_carried_from_asking_run`):
    told before they do."""
    asking = await _asking_run(db, approval)
    if asking is None:
        return False
    return _somebody_elses(ActingPerson(await lent_account(db, asking)), author)


async def _carried_from_asking_run(
    db: AsyncSession, approval: m.ApprovalRequest, reason: str
) -> dict[str, Any]:
    """The person the run that asked acted for, and the trigger that started
    it -- what a delegation carries too (connections design). Nothing when
    that run is unknown or gone: the follow-up then acts for nobody.

    The approver's free-text reason becomes the follow-up's overriding
    instruction, so it acts for that person only when they wrote it themselves
    or nobody wrote anything: someone else's words never run under their
    account. The trigger still travels for display, audit and its own rules,
    so withholding the person is explicit: without the marker the trigger
    would resolve its creator, and a cron's follow-up would run the approver's
    words under the schedule owner's account."""
    asking = await _asking_run(db, approval)
    if asking is None:
        return {}
    acting = await resolve_acting_person(db, asking)
    if reason.strip() and _somebody_elses(acting, approval.decided_by):
        acting = ActingPerson(None, NO_ACTING_PERSON)
    whose = await whose_run(db, asking)
    of_chat = present((asking.context or {}).get("chat_session_id"))
    conversation = await oscar_run_members(db, [asking.id])
    if (of_chat and whose.member_id is None) or (
        asking.id in conversation and conversation[asking.id] != acting.member_id
    ):
        # The chat is gone, so its run is nobody's, whichever agent's it is.
        # The follow-up names no chat: with an account carried on it would be
        # that member's again, acting through her login.
        acting = ActingPerson(None, NO_ACTING_PERSON)
    carried: dict[str, Any] = {
        DECISION_OF_KEY: str(asking.id),
        **carried_person(acting),
        **_whose_work(approval, asking, whose),
        **asker_stamp(
            await asker_after_words(
                db,
                await resolve_asker(db, asking),
                tenant_id=approval.tenant_id,
                words=reason,
                author=approval.decided_by,
            )
        ),
    }
    ctx = asking.context if isinstance(asking.context, dict) else {}
    followup = ctx.get("followup")
    trigger_id = ctx.get("trigger_id") or (
        followup.get("trigger_id") if isinstance(followup, dict) else None
    )
    if trigger_id:
        carried["trigger_id"] = str(trigger_id)
    # A follow-up of a run within a flow's tree stays within it: it never
    # fires a finished-event (`flow_context.FLOW_ROOT_KEY`).
    from oc8.collab.flow_context import flow_tree_keys

    carried.update(flow_tree_keys(ctx))
    return carried


async def carry_out_decision(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    decision: str,
    reason: str,
    option: str | None,
    from_messenger: bool = False,
) -> uuid.UUID | None:
    """Record which option was picked and enqueue the run that acts on it.

    COMMITS `db` (via `enqueue_run`); see its docstring. Returns None, and
    commits nothing, when the organisation may not run: the decision is still
    recorded by the caller, but no run carries it out. `from_messenger`: `reason`
    was written there.
    """
    agent_id = approval.agent_id
    if agent_id is None:
        # Only an agent asks a "decision"; a card without one has nobody to
        # carry it out.
        logger.warning("decision %s not carried out: no agent raised it", approval.id)
        return None
    options = option_labels(approval)
    if option is not None:
        if option not in options:
            raise UnknownOption(option)
        approval.decision_option = option
    await db.flush()

    context: dict[str, Any] = {
        "task": instruction_for(approval, decision=decision, reason=reason),
        **await _carried_from_asking_run(db, approval, reason),
        **_person_of_decision(approval),
    }
    if reason.strip():
        context[COLLEAGUES_KEY] = True
        if from_messenger:
            context[SIGN_IN_ROLE_ENDED] = True
    if PRIVATE_WORDS_KEY in (approval.payload or {}):
        context[PRIVATE_WORDS_KEY] = True
    try:
        run, _published = await enqueue_run(
            db,
            tenant_id=approval.tenant_id,
            agent_id=agent_id,
            context=context,
            source="decision",
            # One run per decision, forever: a double-click on approve must not
            # have the agent act twice on an external system.
            idempotency_key=f"decision:{approval.id}",
        )
    except TenantInactive:
        logger.info(
            "decision %s not carried out: organisation %s is not active",
            approval.id,
            approval.tenant_id,
        )
        return None
    return run.id
