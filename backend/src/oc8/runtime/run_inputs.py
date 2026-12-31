"""Writing to a running run (spec §3.2).

The input runs under the RUN's authority, so the only people who may write are
the run's person (its chat's member, or the member whose id core stored on it
or whose schedule it acts for -- `oc8.runtime.person.whose_run`) or, for
the agent's own autonomous run (schedule, webhook, delegation with nobody
behind it and nobody's account), the agent's managers. The same "whose run"
rule as the Live timeline and live watching. Nobody steers somebody else's
run -- a manager neither -- and nobody steers an agent they can no longer reach.
The text is only text: guardrails and approvals judge whatever the agent does
next exactly as before.

Inputs are consumed exactly once, in order, at a step boundary
(`consume_run_inputs`). They live in their own table, never in
`agent_run.context`: the executor holds the run row's lock for the whole run.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import func, select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.authz.authority import Authority
from oc8.authz.last_seen import moves_a_run
from oc8.authz.permissions import AGENT, MANAGE, RUN_CONTROL, perm
from oc8.authz.scope import DepartmentScope
from oc8.chat.reach import reachable_chat_agent
from oc8.copilot.privacy import is_others_oscar_run
from oc8.copilot.redaction import carries_secret_value
from oc8.db.session import tenant_session
from oc8.runtime.fencing import fence, one_line
from oc8.runtime.person import Whose, whose_run
from oc8.runtime.states import TERMINAL, RunState

if TYPE_CHECKING:
    from oc8.auth.principal import Principal
    from oc8.realtime.bus import EventBus

logger = logging.getLogger(__name__)

#: Mirrors `ck_run_input_text` (migration 0112).
MAX_INPUT_CHARS: Final = 4000
#: Unconsumed inputs one run may hold; bounds what a writer can pile up.
#: Steer and queued (`next_turn`) inputs share the cap deliberately: both are
#: words waiting on the same run.
MAX_PENDING_INPUTS: Final = 20


#: How an input reaches the run (spec §5.5): `steer` is read at the run's next
#: step boundary; `next_turn` never is -- it waits for the run to end and then
#: becomes the chat's next turn (`oc8.chat.carry_over`).
Delivery = Literal["steer", "next_turn"]

#: Why an input was refused, for doors that word it themselves (a messenger).
RefusalCode = Literal[
    "empty", "too_long", "secret", "finished", "too_many", "delivered", "not_chat"
]

#: Editing or withdrawing an input that is no longer waiting, or not one's own.
ALREADY_DELIVERED: Final = "This message was already delivered."


class InputRefused(Exception):
    def __init__(self, status_code: int, message: str, code: RefusalCode) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code: RefusalCode = code


@dataclass(frozen=True)
class ConsumedInput:
    id: uuid.UUID
    author_name: str
    text: str
    step: int
    #: Who wrote it. The consumer notes them on the run
    #: (`data_rights.asker`) in the transaction that hands the text over:
    #: `take_run_inputs`'s own could not write the run's row.
    author_member_id: uuid.UUID | None = None


async def may_manage_agent(
    db: AsyncSession, *, agent: m.Agent, authority: Authority, scope: DepartmentScope
) -> bool:
    """Write rights for the agent: `agent:manage` tenant-wide, or in its department."""
    return perm(AGENT, MANAGE) in authority.tenant_wide or scope.may_manage_agents(
        agent.department_id
    )


async def may_stop_run(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    member: m.OrgMember,
    authority: Authority,
    scope: DepartmentScope,
) -> bool:
    """Stopping follows seeing (R63): whoever's run it is by id, whoever wrote
    the turn and whatever was withheld from it -- a stop carries no words and
    lends nothing. The agent's own run as `may_steer_run`."""
    return await _may_control(
        db, run=run, member=member, authority=authority, scope=scope, stop=True
    )


async def may_steer_run(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    member: m.OrgMember,
    authority: Authority,
    scope: DepartmentScope,
) -> bool:
    """Whether `member` may write to `run`, as and when they like."""
    return await _may_control(
        db, run=run, member=member, authority=authority, scope=scope, stop=False
    )


async def _may_control(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    member: m.OrgMember,
    authority: Authority,
    scope: DepartmentScope,
    stop: bool,
) -> bool:
    if member.deleted_at is not None or member.tenant_id != run.tenant_id:
        return False
    # Same predicate as every other chat door: a member who lost the agent
    # cannot steer it, even a run he started himself.
    agent = await reachable_chat_agent(db, authority=authority, scope=scope, agent_id=run.agent_id)
    if agent is None or await is_others_oscar_run(db, run, member.id):
        return False
    # One rule with Live and watch (Ruling 54): somebody's run is steered by
    # that person alone; only the agent's own autonomous run by its managers.
    # A chat's turn is steered by its member only when they wrote it themselves
    # (`Whose.steered_by`): a colleague's words in her chat are not hers to go on
    # with. Her messenger turn is hers (Ruling 58), like any other. A
    # run that acts through a member's personal account (her schedule's chain,
    # a follow-up carrying `on_behalf_of`) is hers too: a manager's words would
    # run with her token. A run that is somebody's without saying whose by an
    # id (Ruling 54 of the rights work: an old one with a name only, or one of
    # a deleted chat) is steered by nobody.
    whose = await whose_run(db, run)
    if whose.is_steered_by(member.id) or (stop and whose.is_own(member.id)):
        return True
    if whose.autonomous:
        # Steering, stopping or continuing the agent's own run controls a run
        # that is not hers: the run doors' rule too (`run:control` in run
        # reach), on top of managing the agent.
        from oc8.chat.reach import reaches_agent_runs

        return await may_manage_agent(
            db, agent=agent, authority=authority, scope=scope
        ) and await reaches_agent_runs(
            db, authority=authority, scope=scope, agent=agent, permission=RUN_CONTROL
        )
    return False


def may_still_take(whose: Whose, author_id: uuid.UUID | None) -> bool:
    """`may_steer_run`'s "who steers it" half, asked again when an input is
    consumed or carried over: the run may have become somebody's since the
    input was accepted (a schedule re-saved by its creator, a follow-up that
    now acts through a member's account). A manager's input to what WAS the
    agent's own run is then not delivered -- never run under her account."""
    if whose.autonomous:
        return True
    return whose.is_steered_by(author_id)


async def _checked_text(db: AsyncSession, *, run: m.AgentRun, text: str) -> str:
    body = text.strip()
    if not body:
        raise InputRefused(422, "message must not be empty", "empty")
    if len(body) > MAX_INPUT_CHARS:
        raise InputRefused(422, f"message is longer than {MAX_INPUT_CHARS} characters", "too_long")
    # The tenant Assistant's secret gate, the same rule and sentence as chat
    # send and every answer door: a credential never reaches its model.
    if carries_secret_value(body):
        agent = await db.get(m.Agent, run.agent_id)
        if agent is not None and agent.is_tenant_assistant:
            from oc8.runtime.clarification import SECRET_REFUSAL

            raise InputRefused(422, SECRET_REFUSAL, "secret")
    return body


async def add_run_input(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    member: m.OrgMember,
    text: str,
    delivery: Delivery = "steer",
    web: bool = False,
    from_messenger: bool = False,
) -> m.RunInput:
    """Queue `text` for `run`. The caller has already checked `may_steer_run`,
    and, for `steer`, that the run's runtime takes messages at all
    (`run_accepts_inputs`): a `next_turn` input never reaches the runtime.

    `web` is the person's "Web" switch for the turn a `next_turn` input
    becomes; a `steer` input never changes the running run's, so it is
    dropped there."""
    moves_a_run(db)
    body = await _checked_text(db, run=run, text=text)
    if delivery == "next_turn" and run.source != "chat":
        # Only a chat turn has a next turn to become; anywhere else the
        # message would wait for ever.
        raise InputRefused(409, "Only a chat answer takes a message for after it.", "not_chat")
    if RunState(run.state) in TERMINAL:
        raise InputRefused(409, "run has already finished", "finished")
    # Serialise writers per run, until commit: the pending cap below is then a
    # real bound, and a lower `seq` is always committed before a higher one, so
    # consumers never see a later input before an earlier one. Not a row lock
    # on agent_run: the executor holds that one for the whole run. The
    # tenant's audit lock first -- this transaction's commit takes it anyway
    # (the chain is written at commit), and one order for both locks
    # everywhere (Ruling 60) is what keeps this from deadlocking with the
    # executor ending the run.
    await lock_run_inputs(db, tenant_id=run.tenant_id, run_id=run.id)
    # Asked again under the lock, from the database: the executor takes the
    # same lock before a run's terminal transition and holds it until that
    # commits, so an input is either accepted before the run ends (and then
    # carried over, Ruling 59) or refused here -- never written to a run that
    # already ended without it.
    state = (
        await db.execute(select(m.AgentRun.state).where(m.AgentRun.id == run.id))
    ).scalar_one_or_none()
    if state is None or RunState(state) in TERMINAL:
        raise InputRefused(409, "run has already finished", "finished")
    pending = (
        await db.execute(
            select(func.count())
            .select_from(m.RunInput)
            .where(m.RunInput.run_id == run.id, m.RunInput.consumed_at.is_(None))
        )
    ).scalar_one()
    if pending >= MAX_PENDING_INPUTS:
        raise InputRefused(429, "too many messages are waiting for this run", "too_many")
    row = m.RunInput(
        tenant_id=run.tenant_id,
        run_id=run.id,
        author_member_id=member.id,
        text=body,
        delivery=delivery,
        web=web and delivery == "next_turn",
        from_messenger=from_messenger,
    )
    db.add(row)
    await db.flush()
    # The text itself stays out of the audit chain (append-only, unencrypted
    # resource JSON); the row id points at it.
    await _audit_input(db, run=run, member=member, row=row, action="run.input_added")
    return row


async def _audit_input(
    db: AsyncSession, *, run: m.AgentRun, member: m.OrgMember, row: m.RunInput, action: str
) -> None:
    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="operator",
        actor_id=member.id,
        category="run",
        action=action,
        resource={
            "run_id": str(run.id),
            "agent_id": str(run.agent_id),
            "input_id": str(row.id),
            "delivery": row.delivery,
            "chars": len(row.text),
        },
        originating_operator=member.subject,
    )


async def _waiting_own_input(
    db: AsyncSession, *, run: m.AgentRun, member: m.OrgMember, input_id: uuid.UUID
) -> m.RunInput:
    """The author's own `next_turn` input to `run`, still waiting, locked --
    under the per-run writer lock, so the executor cannot carry it over or
    cancel it until this commits. None of `run`'s: `LookupError`. Anything
    else (somebody else's, a steer input, already delivered or withdrawn):
    refused with `ALREADY_DELIVERED`."""
    await lock_run_inputs(db, tenant_id=run.tenant_id, run_id=run.id)
    row = (
        await db.execute(
            select(m.RunInput)
            .where(m.RunInput.id == input_id, m.RunInput.run_id == run.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None:
        raise LookupError(input_id)
    if (
        row.author_member_id != member.id
        or row.delivery != "next_turn"
        or row.consumed_at is not None
    ):
        raise InputRefused(409, ALREADY_DELIVERED, "delivered")
    return row


async def edit_queued_input(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    member: m.OrgMember,
    input_id: uuid.UUID,
    text: str,
    web: bool | None = None,
) -> m.RunInput:
    """Change the text of the author's waiting `next_turn` input, and its
    "Web" switch unless `web` is None. The caller has already checked
    `may_steer_run`."""
    body = await _checked_text(db, run=run, text=text)
    row = await _waiting_own_input(db, run=run, member=member, input_id=input_id)
    row.text = body
    if web is not None:
        row.web = web
    await db.flush()
    await _audit_input(db, run=run, member=member, row=row, action="run.input_edited")
    return row


async def cancel_queued_input(
    db: AsyncSession, *, run: m.AgentRun, member: m.OrgMember, input_id: uuid.UUID
) -> m.RunInput:
    """Withdraw the author's waiting `next_turn` input: stamped
    `CANCELLED_STEP`, so it never becomes a turn. The caller has already
    checked `may_steer_run`."""
    row = await _waiting_own_input(db, run=run, member=member, input_id=input_id)
    row.consumed_at = dt.datetime.now(tz=dt.UTC)
    row.consumed_step = CANCELLED_STEP
    await db.flush()
    await _audit_input(db, run=run, member=member, row=row, action="run.input_cancelled")
    return row


#: `cancellation_kind` of a run stopped because it came to act for someone
#: other than a person whose words it had already received (`steering_went_stale`).
OWNERSHIP_CHANGED_KIND: Final = "ownership_changed"
OWNERSHIP_CHANGED_OUTPUT: Final = (
    "Stopped: this run now acts for someone other than a person who wrote to it."
)


async def steering_went_stale(db: AsyncSession, run: Any) -> bool:
    """Has the run come to be somebody else's since it RECEIVED an input?

    Consuming re-checks only what is still waiting (`may_still_take`). An
    input already in the run's conversation stays there: if the run now acts
    through another person's account (a schedule re-saved by its creator, an
    `on_behalf_of` that appeared), continuing would act on those words with
    that person's token. Asked at every step boundary where the run would
    otherwise go on -- the executor's and the isolated `/step`'s cancel probe
    -- so the run stops instead. A plain read; nothing when nobody wrote."""
    authors = list(
        (
            await db.execute(
                select(m.RunInput.author_member_id)
                .where(
                    m.RunInput.run_id == run.id,
                    m.RunInput.consumed_at.is_not(None),
                    m.RunInput.consumed_step >= 0,
                )
                .distinct()
            )
        ).scalars()
    )
    if not authors:
        return False
    whose = await whose_run(db, run)
    if whose.autonomous:
        return False
    return any(not may_still_take(whose, author) for author in authors)


async def lock_run_inputs(db: AsyncSession, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """The per-run writer lock, until commit, taken by every writer and by the
    executor before a run's end. Always AFTER the tenant's audit lock, which
    this takes first (Ruling 60: one order, so writers and the executor can
    never wait on each other in a circle). The audit chain is written at
    commit and takes that lock again there -- reentrant, so the order holds."""
    from oc8.audit.chain import lock_tenant_audit

    await lock_tenant_audit(db, tenant_id)
    await db.execute(
        sql_text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"run_input:{run_id}"},
    )


#: `consumed_step` of an input the run never read because it ended first: it
#: became the next turn of the same chat (Ruling 59). Not a step. Set only
#: together with that turn, in one transaction (Ruling 61).
CARRIED_OVER_STEP: Final = -1
#: `consumed_step` of an input the run never received: by the time it was
#: consumed, the run was no longer one its author may steer (`may_still_take`).
REFUSED_STEP: Final = -2
#: `consumed_step` of a `next_turn` input that never became a turn: its author
#: withdrew it, or the run it waited on was stopped (stop means stop).
CANCELLED_STEP: Final = -3


async def unread_run_inputs(
    db: AsyncSession,
    *,
    run_id: uuid.UUID,
    deliveries: Sequence[Delivery] = ("steer", "next_turn"),
) -> list[m.RunInput]:
    """The inputs of `deliveries` that `run_id` has not read, in acceptance
    order, locked."""
    return list(
        (
            await db.execute(
                select(m.RunInput)
                .where(
                    m.RunInput.run_id == run_id,
                    m.RunInput.delivery.in_(list(deliveries)),
                    m.RunInput.consumed_at.is_(None),
                )
                .order_by(m.RunInput.seq)
                .with_for_update()
            )
        ).scalars()
    )


async def consume_run_inputs(
    db: AsyncSession, *, run_id: uuid.UUID, step: int
) -> list[ConsumedInput]:
    """Take every waiting `steer` input for `run_id`, in acceptance order, and
    stamp it. A `next_turn` input is never the run's to read (spec §5.5).

    One consumer per run at a time: a rival that finds the per-run consumer
    lock taken gets nothing rather than waiting or taking newer inputs past
    older ones the holder still has. Each input is delivered once, in order.
    The lock is transaction-scoped -- consume in a short transaction."""
    got = (
        await db.execute(
            sql_text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"run_input_consume:{run_id}"},
        )
    ).scalar_one()
    if not got:
        return []
    rows = await unread_run_inputs(db, run_id=run_id, deliveries=("steer",))
    if not rows:
        return []
    # The door's "whose run" check, made again now (as carry-over does,
    # Rulings 60/61): the run's columns as the database has them -- never a
    # copy cached in `db`, and without touching that copy.
    run = (
        await db.execute(
            select(m.AgentRun.source, m.AgentRun.context, m.AgentRun.tenant_id).where(
                m.AgentRun.id == run_id
            )
        )
    ).one_or_none()
    whose = await whose_run(db, run) if run is not None else None
    now = dt.datetime.now(tz=dt.UTC)
    authors: dict[uuid.UUID, str] = {}
    live: dict[uuid.UUID, uuid.UUID | None] = {}
    out: list[ConsumedInput] = []
    for row in rows:
        row.consumed_at = now
        if row.author_member_id not in live:
            author = await db.get(m.OrgMember, row.author_member_id)
            live[row.author_member_id] = (
                author.id if author is not None and author.deleted_at is None else None
            )
        if whose is None or not may_still_take(whose, live[row.author_member_id]):
            row.consumed_step = REFUSED_STEP
            logger.info("run %s: input %s not delivered: no longer the author's", run_id, row.id)
            continue
        row.consumed_step = step
        if row.author_member_id not in authors:
            authors[row.author_member_id] = await _author_name(db, row.author_member_id)
        out.append(
            ConsumedInput(
                id=row.id,
                author_name=authors[row.author_member_id],
                text=row.text,
                step=step,
                author_member_id=row.author_member_id,
            )
        )
    await db.flush()
    return out


async def take_run_inputs(
    tenant_id: uuid.UUID, *, run_id: uuid.UUID, step: int, probe: AsyncSession | None = None
) -> list[ConsumedInput]:
    """`consume_run_inputs` in its OWN short transaction, for the in-process
    engine, whose session is the executor's run-long one.

    Committed before the engine appends the messages: the stamped row (author,
    text, `consumed_step`) is itself the durable copy of the message the run
    received, written in the same transaction as the stamp. The engine's
    conversation lives only in memory for one leg, so a later leg rebuilds
    those messages from these rows (`delivered_run_inputs`) -- a crash after
    this commit loses nothing the run can still act on. Consuming inside the
    run-long transaction instead would hold the consumer lock and row locks
    for the whole run and hide the stamp (and the composer's "read") until
    the run ends.

    `probe` (the caller's own session) is asked first, with a plain read, so
    the common step with nothing waiting opens no second connection."""
    if probe is not None and not await has_pending_run_inputs(probe, run_id=run_id):
        return []
    async with tenant_session(tenant_id) as db:
        return await consume_run_inputs(db, run_id=run_id, step=step)


async def has_pending_run_inputs(
    db: AsyncSession, *, run_id: uuid.UUID, delivery: Delivery | None = "steer"
) -> bool:
    """Does an unread input of `delivery` (None: of either) wait for `run_id`?
    By default what the run itself would read: `steer` inputs."""
    waiting = select(m.RunInput.id).where(
        m.RunInput.run_id == run_id, m.RunInput.consumed_at.is_(None)
    )
    if delivery is not None:
        waiting = waiting.where(m.RunInput.delivery == delivery)
    return bool((await db.execute(select(waiting.exists()))).scalar_one())


async def cancel_waiting_next_turn_inputs(
    db: AsyncSession, *, run_id: uuid.UUID
) -> list[ConsumedInput]:
    """Stamp every `next_turn` input still waiting for `run_id` as
    `CANCELLED_STEP`: the run was stopped, and stop means stop. In the
    caller's open transaction, under `lock_run_inputs`; the caller publishes
    the returned inputs after committing, so the composer drops them."""
    rows = await unread_run_inputs(db, run_id=run_id, deliveries=("next_turn",))
    now = dt.datetime.now(tz=dt.UTC)
    for row in rows:
        row.consumed_at = now
        row.consumed_step = CANCELLED_STEP
    await db.flush()
    return [
        ConsumedInput(id=row.id, author_name="", text=row.text, step=CANCELLED_STEP) for row in rows
    ]


async def delivered_run_inputs(db: AsyncSession, *, run_id: uuid.UUID) -> list[ConsumedInput]:
    """Every input `run_id` already received, in acceptance order -- the part
    of the run's conversation a fresh in-process leg (resume, retry) starts
    without. A plain read: no locks, nothing stamped."""
    rows = list(
        (
            await db.execute(
                select(m.RunInput)
                .where(
                    m.RunInput.run_id == run_id,
                    m.RunInput.consumed_at.is_not(None),
                    # Never delivered to this run: carried over to a new
                    # turn, refused when consumed, or a cancelled queued one.
                    m.RunInput.consumed_step.is_distinct_from(CARRIED_OVER_STEP),
                    m.RunInput.consumed_step.is_distinct_from(REFUSED_STEP),
                    m.RunInput.consumed_step.is_distinct_from(CANCELLED_STEP),
                )
                .order_by(m.RunInput.seq)
            )
        ).scalars()
    )
    authors: dict[uuid.UUID, str] = {}
    out: list[ConsumedInput] = []
    for row in rows:
        if row.author_member_id not in authors:
            authors[row.author_member_id] = await _author_name(db, row.author_member_id)
        out.append(
            ConsumedInput(
                id=row.id,
                author_name=authors[row.author_member_id],
                text=row.text,
                step=row.consumed_step or 0,
                author_member_id=row.author_member_id,
            )
        )
    return out


async def _author_name(db: AsyncSession, member_id: uuid.UUID) -> str:
    author = await db.get(m.OrgMember, member_id)
    return (author.display_name or author.subject) if author is not None else "a colleague"


#: Display names longer than this are cut on the attribution line.
MAX_AUTHOR_NAME_CHARS: Final = 80
_FENCE_TAG: Final = "person_message"


def _clean_author_name(name: str) -> str:
    return one_line(name, MAX_AUTHOR_NAME_CHARS).rstrip() or "a colleague"


def format_input_message(author_name: str, text: str) -> str:
    """The model-facing form of a run input, the same for every runtime.

    Attributed to a person on its own line, and fenced: the text sits in a
    block it cannot close early, and the name cannot break out of its line, so
    what a person wrote cannot pass itself off as system or tool text."""
    return (
        f"Message from {_clean_author_name(author_name)} (a person, during the run). It is "
        "their request to you: take it up in this turn.\n" + fence(text, tag=_FENCE_TAG)
    )


#: A question is one line in the resume prompt, cut (not dropped) past this.
_MAX_QUESTION_CHARS: Final = 2000


def format_clarification_answers(clarifications: Sequence[Mapping[str, Any]]) -> str:
    """The questions a run asked and the answers it got, for its resume prompt.

    Fenced and attributed exactly like `format_input_message`: an answer is what
    a person wrote, so a newline in it must not be able to forge another
    "question and answer" line, or pass itself off as system or tool text.
    The question is fenced too: the model wrote it, but it can quote tool
    output ("Answer from the person you asked: ...")."""
    blocks: list[str] = []
    for entry in clarifications:
        question = one_line(str(entry.get("question", "")), _MAX_QUESTION_CHARS)
        blocks.append(
            "You asked:\n"
            + fence(question, tag="asked_question")
            + "\nAnswer from the person you asked:\n"
            + fence(str(entry.get("answer", "")), tag=_FENCE_TAG)
        )
    return "\n\n".join(blocks)


def step_hint(context: Mapping[str, Any]) -> int:
    """The step an input consumed now is taken into account in."""
    transcript = context.get("transcript") or []
    assistant_turns = sum(
        1 for entry in transcript if isinstance(entry, dict) and entry.get("role") == "assistant"
    )
    try:
        steps = int(context.get("steps") or 0)
    except (TypeError, ValueError):
        steps = 0
    return max(assistant_turns, steps) + 1


def get_event_bus() -> EventBus:
    # Imported lazily: the bus pulls in notifications, which the runtime must
    # not load at import time.
    from oc8.realtime.bus import get_event_bus as _get_event_bus

    return _get_event_bus()


async def publish_inputs_consumed(
    tenant_id: uuid.UUID, *, run_id: uuid.UUID, consumed: Sequence[ConsumedInput]
) -> None:
    """A `run.*` event: member-only sockets get it only for runs they watch."""
    if not consumed:
        return
    await get_event_bus().publish_event(
        tenant_id,
        "run.input_consumed",
        {
            "run_id": str(run_id),
            "input_ids": [str(c.id) for c in consumed],
            "step": consumed[0].step,
        },
        source=f"oc8/run/{run_id}",
    )


def runtime_accepts_inputs(adapter: object) -> bool:
    """In-process: the step loop. Containers: the MCP gateway or the isolated
    control plane. A runtime that can reach neither declares
    `accepts_inputs = False`; the composer then offers Stop instead."""
    return bool(getattr(adapter, "accepts_inputs", True))


async def run_accepts_inputs(db: AsyncSession, run: m.AgentRun) -> bool:
    """`runtime_accepts_inputs` by the run's PINNED runtime, the one actually
    executing it. False when that runtime cannot be resolved."""
    # Deferred: the registry reaches the runtime adapters, which import the
    # engine, which reaches this module.
    from oc8.agents.versioning import resolve_version
    from oc8.runtime.registry import RuntimeResolutionError, resolve_runtime

    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return False
    pinned = await resolve_version(db, run, agent)
    try:
        adapter = await resolve_runtime(
            db, tenant_id=run.tenant_id, agent=agent, runtime_ref=pinned["runtime_ref"]
        )
    except RuntimeResolutionError:
        return False
    return runtime_accepts_inputs(adapter)


async def request_stop(
    db: AsyncSession,
    *,
    run: m.AgentRun,
    actor_member_id: uuid.UUID,
    principal: Principal | None,
    door: str = "chat",
    force: bool = False,
) -> None:
    """The composer's Stop: the same run_cancellation row the admin cancel
    writes, so the executor stops the run at its next step boundary -- or,
    with `force`, aborts the call in flight (`record_operator_cancel`). The
    caller has checked `may_stop_run` (or, on a messenger, that the run is
    the sender's own) and refused a terminal run. `principal` is None on a
    messenger, which carries no token; `door` names where the stop came from."""
    from oc8.runtime.cancellation import record_operator_cancel

    await record_operator_cancel(
        db,
        run=run,
        principal=principal,
        actor_id=actor_member_id,
        resource_extra={"door": door},
        force=force,
    )
