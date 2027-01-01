"""Human-loop for a value-gated tool call: an operator's approve/reject on a
suspended run is recorded in the run context and the run is re-queued, so the
worker resumes it and either executes the approved action or skips the rejected
one. Mirrors the clarification (ask_user) resume, one layer up for tool calls.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.approvals.repo import HELD_ON_NAME, department_after_person
from oc8.authz.pdp import Decision, Effect
from oc8.data_rights.asker import end_persons_part, record_text_author
from oc8.data_rights.private_work import PRIVATE_WORDS_KEY
from oc8.data_rights.touched import COLLEAGUES, take_over, take_over_private_words
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.models.identity import OrgMember
from oc8.models.knowledge import McpConnection
from oc8.models.ops import ApprovalRequest
from oc8.models.run import AgentRun
from oc8.runtime.fencing import one_line
from oc8.runtime.person import SIGN_IN_ROLE_ENDED, is_withheld
from oc8.runtime.repository import RunRepository
from oc8.runtime.run_context import (
    append_consumed_approval,
    append_resolved_approval,
    merge_context,
)
from oc8.runtime.states import RunState

#: In an entry of a direct call: the login its card was raised for
#: (`connections.direct_access.login_mark`), and whose it is ("own": the person's). A yes is
#: to a call on that login (`agent.engine`).
HELD_ON_LOGIN: Final = "held_on_login"
HELD_ON_ACCOUNT: Final = "held_on_account"
#: How long a rejection reason may be when the model is told it.
REASON_LIMIT: Final = 500
#: Who rejected a call, when the decider has no name the model may be told.
NO_DECIDER: Final = "a reviewer"
#: What the model is told about a rejected call that carries no reason.
REJECTED: Final = "operator rejected this action"

#: The arguments a person may rewrite on a held call before approving it:
#: the text of a message, never who it goes to or which record it touches --
#: so the guards that held the call (one message per record, the recipient
#: keys, the record a policy names) still hold the edited one. Core-neutral:
#: the same names the chat's card reads a message from.
EDITABLE_KEYS: Final = frozenset(
    {"body", "text", "message", "content", "body_text", "body_html", "comment", "subject", "title"}
)
#: How long an edited text may be.
EDIT_LIMIT: Final = 100_000


class InvalidEdit(ValueError):
    """An edit that changes more than a message's text."""


def checked_edit(
    original: Mapping[str, Any], edited: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """The edited arguments, or None when nothing was changed. Refuses
    (`InvalidEdit`) an edit that adds or drops an argument, or changes one
    that is not the text of a message (`EDITABLE_KEYS`)."""
    if edited is None:
        return None
    if set(edited) != set(original):
        raise InvalidEdit("an edit may not add or remove arguments")
    for key, value in edited.items():
        if value == original[key]:
            continue
        if key not in EDITABLE_KEYS:
            raise InvalidEdit(f"{key!r} may not be edited")
        if not isinstance(value, str) or not isinstance(original[key], str):
            raise InvalidEdit(f"{key!r} must stay a text")
        if len(value) > EDIT_LIMIT:
            raise InvalidEdit(f"{key!r} is too long")
    changed = dict(edited)
    return None if changed == dict(original) else changed


def call_signature(tool: str, arguments: dict[str, Any]) -> str:
    """Same signature the engine computes, so a decision made here matches the
    call when the run replays it."""
    return tool + "\n" + json.dumps(arguments, sort_keys=True, default=str)


#: `HeldCall.connection_id` of a connection's tool whose connection the run
#: does not have (any more): the id of no connection, and no core tool either.
UNRESOLVED: Final = ""


@dataclass(frozen=True)
class HeldCall:
    """A call as a decision is matched to it: what is called, and on which
    system (R64). Two systems may offer the same tool, so a decision about
    one says nothing about the same call on the other -- two connections of
    one capa included."""

    #: `call_signature` of the call.
    sig: str
    #: The connection's id; None for a tool of no connection (a core tool),
    #: `UNRESOLVED` for a connection's tool without its connection.
    connection_id: str | None = None
    #: Whether nothing else of the run offers this tool, so that a decision
    #: stored without its connection can only be about this one.
    alone: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class CallTarget:
    """Where a call goes: `HeldCall` without the call."""

    connection_id: str | None
    alone: bool

    def call(self, sig: str) -> HeldCall:
        return HeldCall(sig, self.connection_id, self.alone)


def call_target(
    context: Mapping[str, Any],
    *,
    connection_id: uuid.UUID | None,
    core: bool,
    tool: str,
    systems: Collection[str],
    core_names: Collection[str],
) -> CallTarget:
    """Where a call to `tool` (its real name) goes, for a runtime that keeps
    the run's routes in its context. `core`: a tool of no connection.
    `systems`: the names of the connections the run may reach;
    one that took no part in the listing may offer the tool too, which is
    doubt. `core_names`: the names a tool of no connection can have."""
    routes = context.get("tool_routes")
    pairs = [
        (str(pair[0]), str(pair[1]))
        for pair in (routes.values() if isinstance(routes, Mapping) else ())
        if isinstance(pair, list) and len(pair) == 2
    ]
    offering = {name for name, offered in pairs if offered == tool}
    if core:
        return CallTarget(None, alone=not offering)
    listed = {name for name, _ in pairs}
    alone = len(systems) <= 1 or (len(offering) == 1 and set(systems) <= listed)
    return CallTarget(
        str(connection_id) if connection_id is not None else UNRESOLVED,
        alone=alone and tool not in core_names,
    )


async def _system_told(
    db: AsyncSession, run: AgentRun, approval: ApprovalRequest, tool: str
) -> dict[str, str]:
    """The name of the system the call was held for, when the run was offered
    the tool on more than one: its bare name would then point at either. A
    runtime that keeps no routes names the call as the model knows it."""
    routes = (run.context or {}).get("tool_routes")
    offered = [
        pair
        for pair in (routes.values() if isinstance(routes, Mapping) else ())
        if isinstance(pair, list) and len(pair) == 2 and pair[1] == tool
    ]
    held_on = uuid_or_none(approval.payload.get("connection_id"))
    if len(offered) < 2 or held_on is None:
        return {}
    conn = await db.get(McpConnection, held_on)
    return {"system": conn.name} if conn is not None else {}


def _called(entry: Mapping[str, Any]) -> str:
    """The tool of a decided call as the model is told it."""
    system = one_line(str(entry.get("system") or ""), 120)
    tool = str(entry.get("tool"))
    return f"{tool} on the system {json.dumps(system, ensure_ascii=False)}" if system else tool


async def _decider_name(db: AsyncSession, approval: ApprovalRequest) -> str:
    """The decider's display name, as the approval card shows it; "" when
    there is none. A name that is an email address is not told to a model."""
    if approval.decided_by is None:
        return ""
    member = await db.get(OrgMember, approval.decided_by)
    name = one_line(member.display_name or "", 120) if member is not None else ""
    return "" if "@" in name else name


async def open_parking_cards(
    db: AsyncSession,
    *,
    task_id: uuid.UUID,
    actions: Sequence[str],
    skip_locked: bool = False,
) -> list[ApprovalRequest]:
    """The task's pending cards of `actions`, locked FOR UPDATE: what a run of
    the task may be parked on. For a cancel waking the run (cancellation.py);
    no person reads these, so the department scope does not apply."""
    return list(
        (
            await db.execute(
                select(ApprovalRequest)
                .where(
                    ApprovalRequest.task_id == task_id,
                    ApprovalRequest.status == "pending",
                    ApprovalRequest.action_type.in_(list(actions)),
                )
                .with_for_update(skip_locked=skip_locked)
            )
        )
        .scalars()
        .all()
    )


async def run_of_approval(db: AsyncSession, approval: ApprovalRequest) -> AgentRun | None:
    """The run that raised `approval`, or None.

    Every turn of an agent chat or a Copilot conversation runs on ONE task, so
    "the run of this task" is ambiguous from the second turn on: every raiser
    names its run in the payload, and that run must be of this task. A card
    raised before raisers did so (still pending across an upgrade) falls back
    to the task's latest run started before the card -- turns of one task run
    one after another, so that is the one that raised it."""
    if approval.task_id is None:
        return None
    raw_run = (approval.payload or {}).get("run_id")
    if raw_run:
        try:
            run = await db.get(AgentRun, uuid.UUID(str(raw_run)))
        except ValueError:
            return None
        return run if run is not None and run.task_id == approval.task_id else None
    query = select(AgentRun).where(AgentRun.task_id == approval.task_id)
    if approval.created_at is not None:
        query = query.where(AgentRun.created_at <= approval.created_at)
    return (
        await db.execute(query.order_by(AgentRun.created_at.desc()).limit(1))
    ).scalar_one_or_none()


async def run_of_decided_approval(db: AsyncSession, approval_id: uuid.UUID) -> AgentRun | None:
    """The run that raised the ALREADY-decided approval `approval_id`, or None
    -- for the agent's learning (`learning.outcomes`), after the decision
    committed. No person reads the card here."""
    approval = await db.get(ApprovalRequest, approval_id)
    if approval is None or approval.status == "pending":
        return None
    return await run_of_approval(db, approval)


async def runs_of_decided_approvals(
    db: AsyncSession, approval_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """`run_of_decided_approval` for many cards: by card, the id of its run.
    One whose run nobody can tell is left out. No person reads the cards here."""
    cards = list(
        await db.scalars(
            select(ApprovalRequest).where(
                one_of(ApprovalRequest.id, approval_ids), ApprovalRequest.status != "pending"
            )
        )
    )
    return await runs_of_approvals(db, cards)


async def runs_of_approvals(
    db: AsyncSession, cards: Collection[ApprovalRequest]
) -> dict[uuid.UUID, uuid.UUID]:
    """`run_of_approval` for many cards: by card, the id of its run. One whose run nobody
    can tell is left out. Whether anybody may read the cards is the caller's to ask."""
    named = {c.id: run_id for c in cards if (run_id := uuid_or_none(_run_named(c))) is not None}
    rows = await db.execute(
        select(AgentRun.id, AgentRun.task_id).where(one_of(AgentRun.id, named.values()))
    )
    task_of = {run_id: task_id for run_id, task_id in rows}
    found: dict[uuid.UUID, uuid.UUID] = {}
    for card in cards:
        run_id = named.get(card.id)
        if run_id is not None:
            if card.task_id is not None and task_of.get(run_id) == card.task_id:
                found[card.id] = run_id
        elif (run := await run_of_approval(db, card)) is not None:
            found[card.id] = run.id
    return found


def _run_named(approval: ApprovalRequest) -> object:
    return (approval.payload or {}).get("run_id")


async def resolve_tool_approval(
    db: AsyncSession,
    *,
    approval: ApprovalRequest,
    decision: str,
    edited_arguments: dict[str, Any] | None = None,
    from_messenger: bool = False,
) -> AgentRun | None:
    """Record a tool_send approval decision on its run and re-queue the run.

    Returns the run to publish, or None if no run can be resumed (e.g. the run
    already moved on). `decision` is "approve" or "reject".

    `edited_arguments` (approve only, `checked_edit`): the person rewrote the
    message before approving it. The call as held is recorded REJECTED,
    pointing at the edit, and the edited call APPROVED -- so the agent runs
    the edited call through every path's own guards and claim, and nothing
    in any path has to swap arguments. A model that does not reproduce the
    edit exactly makes a new call, which is asked again: never sent unseen.

    The decider's own words (the reason) end the part of the run's person when
    that is somebody else (`end_persons_part`, R62): in this transaction, so
    they never lie in the run without the mark. The call they approved still
    runs as it was asked (`as_asked` on its entry, `runs_as_asked`).

    `from_messenger`: decided from one. With words the run also no longer uses the role its
    web turn was sent with, whoever wrote them (`person.claimed_role`).
    """
    if approval.task_id is None:
        return None
    if decision == "approve" and department_after_person(approval) is not None:
        # The person's approval of a write a department's policy holds is
        # never the call's approval: the department's card that it raises
        # (decide_approval) is the one that resumes the run (spec §1).
        return None
    run = await run_of_approval(db, approval)
    if run is None:
        return None

    words = bool((approval.reason or "").strip())
    ended = await end_persons_part(db, run, approval.decided_by) if words else {}
    as_it_was_asked = bool(ended) and not is_withheld(run.context)
    if words and from_messenger:
        ended = {**ended, SIGN_IN_ROLE_ENDED: True}
    if ended:
        await merge_context(db, run, ended)
    if PRIVATE_WORDS_KEY in approval.payload:
        await take_over_private_words(db, run)
    if (decision == "reject" and words) or edited_arguments is not None:
        # The model is told who it was, and why (`rejection_text`).
        await take_over(db, run, {COLLEAGUES})

    tool = str(approval.payload.get("tool", ""))
    arguments = approval.payload.get("arguments") or {}
    # The system the call was held for (`HeldCall`): None for a tool of no
    # connection, and nothing when the card does not say.
    held_on: dict[str, Any] = {
        key: approval.payload[key]
        for key in ("connection_id", HELD_ON_NAME)
        if key in approval.payload
    } | await _system_told(db, run, approval, tool)
    direct = approval.payload.get("direct_access")
    if isinstance(direct, dict) and "login" in direct:
        held_on |= {HELD_ON_LOGIN: direct["login"], HELD_ON_ACCOUNT: direct.get("account")}
    decider = await _decider_name(db, approval)
    if decision == "approve" and edited_arguments is not None:
        await append_resolved_approval(
            db,
            run,
            {
                "sig": call_signature(tool, arguments),
                "tool": tool,
                "arguments": arguments,
                **held_on,
                "decision": "reject",
                "reason": "",
                "decided_by_name": decider,
                "edited_to": edited_arguments,
            },
        )
        arguments = edited_arguments
    # Recorded FIRST and unconditionally. A long-lived runtime driving tools
    # through the MCP gateway is still RUNNING -- nothing exits, so nothing moves
    # the run to waiting_for_approval -- and it will retry the held call itself.
    # Bailing out before this (as this function used to) dropped the operator's
    # decision on the floor: the retry raised a second approval, and a human could
    # approve forever without the agent ever proceeding.
    #
    # Appended in ONE statement rather than read-merge-written here: the run is
    # still executing, so the executor is about to write its own keys to the same
    # JSONB column from a snapshot that predates this decision. See run_context.
    await append_resolved_approval(
        db,
        run,
        {
            "sig": call_signature(tool, arguments),
            "tool": tool,
            "arguments": arguments,
            **held_on,
            "decision": decision,
            # What the model is told about a rejection (`rejection_text`).
            "reason": one_line(approval.reason or "", REASON_LIMIT),
            "decided_by_name": decider,
            # Names the approval, so the call that uses it up can say which
            # one it used (`claim_approval`).
            "approval_id": str(approval.id),
            **({"as_asked": True} if as_it_was_asked and decision == "approve" else {}),
            # Only a raiser that saw the call pass read-before-write sets it.
            **(
                {
                    "read_before_write_ok": True,
                    "gate_connection": str(approval.payload.get("gate_connection") or ""),
                }
                if approval.payload.get("read_before_write_ok") is True
                else {}
            ),
        },
    )
    if decision == "reject" and words:
        # The model is told the reason (`rejection_text`).
        await record_text_author(db, run, approval.decided_by)
    await db.flush()

    # Closing half of the parking race: if the executor's own transition to
    # WAITING_FOR_APPROVAL is in flight concurrently, the UPDATE above blocks on
    # its row lock until that transition commits -- so by the time this line
    # runs, the run may already be parked even though it was still RUNNING when
    # `run` was first loaded above. Re-read rather than trust the in-memory copy,
    # or a decision landing in exactly that sub-window reads a stale "running"
    # and is declined here, forever (the executor's requeue_if_already_decided
    # covers the OTHER half: a decision already committed before the run parks).
    # populate_existing forces this to hit the database instead of returning the
    # identity-mapped (and now stale) object.
    run = await db.get(AgentRun, run.id, populate_existing=True)
    if run is None or run.state != RunState.WAITING_FOR_APPROVAL.value:
        # Decision recorded, but there is nothing to wake: either a live runtime
        # will pick it up on its next attempt, or the run has already moved on.
        return None

    await RunRepository(db).transition(run, RunState.QUEUED)
    await db.flush()
    return run


def rejection_text(entry: Mapping[str, Any]) -> str:
    """What the model is told about a call a person rejected: who and why,
    when they gave a reason, so it changes course instead of retrying.
    A call a person edited before approving it is "rejected" as it was:
    the model is told the edited call, which is the one approved."""
    edited = entry.get("edited_to")
    if isinstance(edited, dict):
        name = one_line(str(entry.get("decided_by_name") or ""), 120) or NO_DECIDER
        return (
            f"{name} edited this before approving it -- do NOT run this version. "
            "Run exactly this call instead, it is approved: "
            f"{_called(entry)} with {json.dumps(edited, ensure_ascii=False)}"
        )
    reason = one_line(str(entry.get("reason") or ""), REASON_LIMIT)
    if not reason:
        return REJECTED
    name = one_line(str(entry.get("decided_by_name") or ""), 120) or NO_DECIDER
    return f"rejected by {name}: {reason}. Adjust your approach instead of retrying the same call."


def _approved_line(entry: Mapping[str, Any]) -> str:
    return (
        "APPROVED — carry out exactly this action now: "
        f"{_called(entry)} with {json.dumps(entry['arguments'], ensure_ascii=False)}"
    )


def _rejected_line(entry: Mapping[str, Any]) -> str:
    call = f"{_called(entry)} with {json.dumps(entry['arguments'], ensure_ascii=False)}"
    if isinstance(entry.get("edited_to"), dict):
        return (
            "REPLACED — the person edited this action before approving it; do NOT "
            f"carry out this version: {call}"
        )
    line, why = f"REJECTED — do NOT carry out this action: {call}", rejection_text(entry)
    return line if why == REJECTED else f"{line} — {why}"


def _decided_lines(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line for each decision: the approved calls, then the rejected ones."""
    return [
        *(_approved_line(e) for e in entries if e.get("decision") == "approve"),
        *(_rejected_line(e) for e in entries if e.get("decision") == "reject"),
    ]


def resume_instruction(entries: list[dict[str, Any]], *, already_run: Collection[str] = ()) -> str:
    """A focused instruction for the resumed leg: perform exactly the
    approved calls (so the model reproduces them and the engine's pre-decision
    executes them), and do not perform the rejected ones. A run without a
    conversation gets it in place of its task, so the model does not replay
    earlier read/write steps; a chat turn of the in-process engine gets it
    after its conversation (`agent.preamble.Resume`).

    Every approved entry is an order: a run's text goes through `resume_told`,
    which leaves out the ones used up and names them in `already_run`."""
    return "\n".join(
        [
            "Resuming after a decision. A person decided one or more actions. Do NOT "
            "repeat earlier steps (no new searches, no new notes).",
            *already_run,
            *_decided_lines(entries),
            "Then sum up in 1-2 sentences and call no further tools.",
        ]
    )


def pre_decided_map(entries: list[dict[str, Any]]) -> dict[str, str]:
    """signature -> "approve"|"reject", for the engine to honour on replay."""
    return {e["sig"]: e["decision"] for e in entries if e.get("sig") and e.get("decision")}


#: Prefix of the delivery marker an approval leaves when its call runs.
APPROVAL_MARKER = "approval#"


class Decisions:
    """An operator's decisions on held calls, as a run may still use them.

    One approval covers exactly ONE execution of the call it approved (E2E N1,
    security review): read from `resolved_tool_approvals` minus what
    `consumed_tool_approvals` already used up, so an identical repeat in the
    same run is a new call -- asked again, or guarded when it runs
    unattended. Two approvals of the same call cover two executions. A
    rejection stays: it is never used up.

    A decision, either way, counts only for the system its card was raised
    for (`HeldCall`, R64). One stored before decisions named it counts only
    for a call nothing else of the run could have made (`HeldCall.alone`).

    Every path that honours a decision reads it through here -- the engine,
    the MCP gateway, the isolated runtime's /tool and /tools, its local-tool
    pre-verdict and a held call's re-run -- and claims the approval BEFORE
    the call runs, through `claim_approval`.
    """

    def __init__(self, context: Mapping[str, Any] | None) -> None:
        ctx = context or {}
        #: Every decision, in order.
        self.resolved: list[dict[str, Any]] = [
            e
            for e in ctx.get("resolved_tool_approvals") or []
            if isinstance(e, dict) and e.get("sig") and e.get("decision")
        ]
        consumed = [c for c in ctx.get("consumed_tool_approvals") or [] if isinstance(c, dict)]
        used = {str(c.get("key")) for c in consumed}
        #: call id -> (its signature, the approval claimed for it before it
        #: ran). Bound to the signature: a call id is the model's, and a
        #: different call reusing it must never ride on the claim.
        self.claimed_calls: dict[str, tuple[str, str]] = {
            str(c["call_id"]): (str(c.get("sig")), str(c.get("key")))
            for c in consumed
            if c.get("call_id")
        }
        #: approval key -> its entry, for what the approval carries.
        self.entries: dict[str, dict[str, Any]] = {}
        #: The keys of the approvals not yet used up, in order.
        self.open: list[str] = []
        seen: dict[str, int] = {}
        for e in self.resolved:
            if e["decision"] != "approve":
                continue
            sig = e["sig"]
            seen[sig] = seen.get(sig, 0) + 1
            key = str(e.get("approval_id") or f"{sig}#{seen[sig]}")
            self.entries[key] = e
            if key not in used:
                self.open.append(key)
        states = {
            str(c["id"]): str(c.get("state"))
            for c in ctx.get("toolCalls") or []
            if isinstance(c, dict) and c.get("id")
        }
        #: approval key -> how the call that used it ended, where the run recorded it.
        self.outcomes: dict[str, str] = {
            str(c.get("key")): states[str(c["call_id"])]
            for c in consumed
            if str(c.get("call_id") or "") in states
        }

    @classmethod
    def of(cls, decided: Decisions | Mapping[str, str] | None) -> Decisions | None:
        """A plain `signature -> verdict` map as unused decisions."""
        if decided is None or isinstance(decided, Decisions):
            return decided
        return cls(
            {"resolved_tool_approvals": [{"sig": k, "decision": v} for k, v in decided.items()]}
        )

    @staticmethod
    def _about(entry: Mapping[str, Any], call: HeldCall) -> bool:
        """Whether the decision is about this call, on this system."""
        if entry.get("sig") != call.sig:
            return False
        if "connection_id" not in entry:
            return call.alone
        return bool(entry["connection_id"] == call.connection_id)

    def entry(self, call: HeldCall) -> dict[str, Any]:
        """The latest resolved entry of this call, `{}` when nobody decided it."""
        return next((e for e in reversed(self.resolved) if self._about(e, call)), {})

    def told_about(self, call: HeldCall) -> dict[str, Any]:
        """The entry whose reason a refused call may be told: its own, and
        for a call whose system the run no longer has, the one about the same
        call when all of those are of one system. It decides nothing."""
        if call.connection_id != UNRESOLVED:
            return self.entry(call)
        same = [e for e in self.resolved if e["sig"] == call.sig]
        one = len({str(e.get("connection_id")) for e in same}) == 1
        return same[-1] if one else {}

    def of_a_changed_system(self, tool: str, systems: Mapping[str, uuid.UUID]) -> bool:
        """Whether `tool`, which none of the run's `systems` offers by that
        name, was decided about for one that is not among them any more, or
        not under the name it had."""
        return any(
            str(systems.get(e[HELD_ON_NAME])) != e["connection_id"]
            if e.get(HELD_ON_NAME)
            else e["connection_id"] not in {str(each) for each in systems.values()}
            for e in self.resolved
            if e.get("tool") == tool and e.get("connection_id")
        )

    def open_on_its_system(self, call: HeldCall) -> list[dict[str, Any]]:
        """The approvals of this call not yet used up that were given for the
        system it goes to, or, once the run cannot tell that, for any. They
        decide nothing: `approvals.changed_system` says what became of them."""
        return [
            entry
            for entry in (self.entries[key] for key in self.open)
            if entry["sig"] == call.sig
            and entry.get("connection_id")
            and call.connection_id in (UNRESOLVED, entry["connection_id"])
        ]

    def open_entries(self) -> list[dict[str, Any]]:
        """The approvals not yet used up, in order."""
        return [self.entries[key] for key in self.open]

    def open_for(self, call: HeldCall) -> list[str]:
        """The keys of this call's approvals not yet used up, in order."""
        return [key for key in self.open if self._about(self.entries[key], call)]

    def get(self, call: HeldCall) -> str | None:
        """The verdict that still stands for this call."""
        verdict = self.entry(call).get("decision")
        if verdict == "approve" and not self.open_for(call):
            return None
        return verdict

    def __bool__(self) -> bool:
        """Whether anybody decided anything for this run -- a resume leg --
        even if every approval is used up by now."""
        return bool(self.resolved)

    def approved(self, call: HeldCall) -> bool:
        return self.get(call) == "approve"

    def available(self, call: HeldCall) -> int:
        """How many executions of this call the open approvals still cover."""
        return len(self.open_for(call)) if self.approved(call) else 0

    def discard(self, key: str) -> None:
        """Forget one approval found used up elsewhere."""
        if key in self.open:
            self.open.remove(key)

    def carries(self, call: HeldCall, connection_id: uuid.UUID | None) -> bool:
        """Whether an unused approval of this very call takes it to that system. Never a call
        without a system of its own (a core tool, one whose system is gone), whatever
        connection the run would fall back to for it."""
        return (
            connection_id is not None
            and call.connection_id == str(connection_id)
            and self.available(call) > 0
        )

    def open_systems(self) -> set[uuid.UUID]:
        """The connections an approved call not made yet goes to."""
        ids = (uuid_or_none(self.entries[key].get("connection_id")) for key in self.open)
        return {each for each in ids if each is not None}

    def claimed_call(self, call_id: str, call: HeldCall) -> str | None:
        """The approval claimed for this very call -- same id AND the same
        call -- before it ran, if any."""
        sig, key = self.claimed_calls.get(call_id, ("", ""))
        if sig != call.sig or not self._about(self.entries.get(key, {}), call):
            return None
        return key

    def drop(self, call: HeldCall) -> str | None:
        """Forget the next open approval of this call; its key."""
        key = next(iter(self.open_for(call)), None)
        if key is not None:
            self.open.remove(key)
        return key


#: What is said of an action whose approval is used up, by the state its call
#: was recorded with. A call without a record (the tool gateway keeps no call
#: id with the use) may have failed, so nothing is claimed about it.
_RUN_ALREADY: Final = {
    "done": "ALREADY CARRIED OUT",
    "failed": "ALREADY TRIED, IT FAILED",
}
_RUN_UNKNOWN: Final = "ALREADY RUN, whether it worked is not known"


def _already_run(decisions: Decisions) -> list[str]:
    """One line for each approved action that was run on its approval. One that
    was approved anew since is an order again, not named here."""
    ordered = {(e["sig"], e.get("connection_id")) for e in decisions.open_entries()}
    lines: list[str] = []
    for key, entry in decisions.entries.items():
        if key in decisions.open or (entry["sig"], entry.get("connection_id")) in ordered:
            continue
        said = _RUN_ALREADY.get(decisions.outcomes.get(key, ""), _RUN_UNKNOWN)
        call = f"{_called(entry)} with {json.dumps(entry.get('arguments'), ensure_ascii=False)}"
        lines.append(f"{said} — do NOT repeat this action: {call}")
    return lines


def _still_told(decisions: Decisions) -> list[dict[str, Any]]:
    """The approvals not yet used up, and every rejection."""
    rejected = [e for e in decisions.resolved if e["decision"] == "reject"]
    return [*decisions.open_entries(), *rejected]


def resume_told(decisions: Decisions) -> str | None:
    """`resume_instruction` for a run as it stands: only the approvals still
    open are orders, the used ones are named as run. None when nothing is open
    and nothing was rejected -- then no decision is left to carry out, and the
    leg goes on with its task (`with_decisions`)."""
    still = _still_told(decisions)
    return resume_instruction(still, already_run=_already_run(decisions)) if still else None


def with_decisions(task_text: str, decisions: Decisions | None) -> str:
    """The task of a leg that goes on with it -- no decision is left to carry
    out, or a person's answer woke it -- with what was decided so far: the
    actions already run on an approval and the rejected ones, so that they are
    not done again, and the approved ones not run yet."""
    lines = (
        [*_already_run(decisions), *_decided_lines(_still_told(decisions))]
        if decisions is not None
        else []
    )
    return "\n\n".join([task_text, "\n".join(lines)]) if lines else task_text


def told_why(decision: Decision, decisions: Decisions | None, call: HeldCall) -> Decision:
    """A refused call somebody rejected in words says so: those words may be
    what ended the run's access to the call at all (R62), or to its system."""
    entry = decisions.told_about(call) if decisions is not None else {}
    if decision.effect is not Effect.DENY or entry.get("decision") != "reject":
        return decision
    return Decision(Effect.DENY, rejection_text(entry)) if entry.get("reason") else decision


def runs_as_asked(decisions: Decisions | None, call: HeldCall) -> bool:
    """Whether this call is the one a decider approved with words of their own
    that ended the part of the run's person (R62): it alone still has that
    person's account and data rights (`person.as_asked`). It must claim the
    approval it stands on, needed or not, so that it does so once."""
    if decisions is None or not decisions.available(call):
        return False
    return decisions.entries[decisions.open_for(call)[0]].get("as_asked") is True


def waits_as_asked(context: Mapping[str, Any] | None) -> bool:
    """Whether the run still has such a call to make: its system must be
    offered and ready for it. What any other call may do is judged per call."""
    decisions = Decisions(context)
    return any(
        runs_as_asked(decisions, HeldCall(entry["sig"], entry.get("connection_id"), alone=True))
        for entry in (decisions.entries[key] for key in decisions.open)
    )


async def live_decisions(
    db: AsyncSession,
    *,
    context: Mapping[str, Any] | None,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID | None,
) -> Decisions:
    """`Decisions` of a run, also dropping an approval whose call already
    ran by its delivery marker -- which lives outside the run context, so a
    leg redelivered after a crash, or a context written back from an older
    copy, cannot make one approval send twice."""
    decisions = Decisions(context)
    if task_id is None:
        return decisions
    from oc8.agent.outward import already_delivered

    for key in list(decisions.open):
        if await already_delivered(
            db, tenant_id=tenant_id, task_id=task_id, target=APPROVAL_MARKER + key
        ):
            decisions.discard(key)
    return decisions


async def drop_used(
    db: AsyncSession, run: AgentRun | None, decisions: Decisions, call: HeldCall
) -> None:
    """Forget the open approvals of this call whose delivery marker says a
    call already used them -- what `claim_approval` would skip -- so a caller
    deciding now, and claiming only at dispatch, counts what is truly left."""
    if run is None or run.task_id is None:
        return
    from oc8.agent.outward import already_delivered

    for key in decisions.open_for(call):
        if await already_delivered(
            db, tenant_id=run.tenant_id, task_id=run.task_id, target=APPROVAL_MARKER + key
        ):
            decisions.discard(key)


async def claim_approval(
    db: AsyncSession,
    run: AgentRun | None,
    decisions: Decisions,
    call: HeldCall,
    *,
    call_id: str | None = None,
    ctx: dict[str, Any] | None = None,
) -> str | None:
    """Claim one unused approval of this call BEFORE the call runs; its key,
    or None when none is left -- then the call is asked again (or refused
    when the run is unattended), never run on a used approval.

    The claim is the approval's delivery marker, inserted
    `ON CONFLICT DO NOTHING RETURNING` (`claim_delivery`): of two requests
    racing on one approval exactly one wins, the other waits for its
    transaction and moves on to the next open approval, if any. The use is
    also appended to the run context (`consumed_tool_approvals`, with the
    `call_id` it was claimed for). A claim is kept when the call then fails:
    the far system may have acted first.

    At-least-once at the edge: the claim commits with the caller's
    transaction. A crash after the call reached the far system but before
    that commit loses the claim, and the redelivered request runs the call
    again -- the window every send-then-record system has; the outward and
    replay records narrow it, nothing here closes it.

    `ctx`: a copy of the context the caller writes back whole, kept in step.
    Without a run (an in-process call with no row) the approval is only
    forgotten in this process."""
    from oc8.agent.outward import claim_delivery

    while decisions.approved(call):
        key = decisions.drop(call)
        if key is None:
            return None
        if run is None:
            return key
        if run.task_id is not None and not await claim_delivery(
            db, tenant_id=run.tenant_id, task_id=run.task_id, target=APPROVAL_MARKER + key
        ):
            continue  # another request used this one; try the next
        entry: dict[str, Any] = {"sig": call.sig, "key": key}
        if call_id is not None:
            entry["call_id"] = call_id
            decisions.claimed_calls[call_id] = (call.sig, key)
        await append_consumed_approval(db, run, entry)
        if ctx is not None:
            ctx["consumed_tool_approvals"] = [*(ctx.get("consumed_tool_approvals") or []), entry]
        return key
    return None
