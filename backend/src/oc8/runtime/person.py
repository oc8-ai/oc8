"""Who, if anybody, a run's work is for (Ruling 18).

`originating_operator` is the person a run ACTS for -- its authority. Some runs
continue a person's work without acting as them: a lead's wake-up after a
delegation, a decision follow-up. Those carry `for_person` (the person's
subject) instead, which grants nothing; it only says whose run it is, so the
Live timeline never shows it as the agent's own autonomous run.

Both are sign-in names, for display. WHOSE run it is, is told by a member id
alone (`conversation_member_sql`): a name is unique among live members only, so
a removed member's can be somebody else's by now. `for_member` is the id that
goes with the name, and grants as little as `for_person`. A run that names
somebody without an id is nobody's -- and still never the agent's own.

Not `on_behalf_of` (`oc8.connections.acting`): that one DOES grant something
-- the account a tool "in the user's context" acts through -- so it is
withheld where these are kept (an approver's own instruction), and set where
these are not (a schedule's chain acts for its creator). Each key answers its
own question.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import (
    ColumnElement,
    Text,
    Uuid,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    not_,
    null,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.db.lists import one_of
from oc8.ids import uuid_or_none

FOR_PERSON: Final = "for_person"
#: The member id of whoever `PERSON_KEYS` name, written by core only, wherever it
#: writes one of those names. On a chat's run that is who WROTE the turn, which
#: may be somebody else than the chat's member (`Whose.steered_by`).
FOR_MEMBER: Final = "for_member"
#: Four values of `acting_person_withheld`: the run was told to act for nobody
#: because of somebody else's OWN words. Its person still sees and stops it,
#: unlike after any other reason (R61, R63). This one: somebody else wrote the
#: chat turn it answers, or that turn was only answered again (R55).
SOMEONE_ELSES_WORDS: Final = "someone_elses_words"
#: ... it is the person's own request, and somebody else answered its question,
#: or decided a held call of it, in their own words since (R61, R62). Its
#: person may still answer it.
WORDS_SINCE: Final = "someone_elses_words_since"
#: ... they went into an earlier stage of its flow, before it started: whose data
#: rights it has says its stamp (`data_rights.asker`). Its person sees it too.
WORDS_IN_AN_EARLIER_STAGE: Final = "someone_elses_words_in_an_earlier_stage"
#: ... and it was nobody's before that, for a reason of its own: it stays so.
NOBODYS_THEN_WORDS: Final = "nobodys_then_someone_elses_words"
#: The reasons that leave the run its person's to see.
STILL_THEIRS_TO_SEE: Final = (SOMEONE_ELSES_WORDS, WORDS_SINCE, WORDS_IN_AN_EARLIER_STAGE)
#: The ones that leave its questions theirs to answer: they asked for the work.
STILL_THEIRS_TO_ANSWER: Final = (WORDS_SINCE, WORDS_IN_AN_EARLIER_STAGE)
#: `for_person` for work that continues SEVERAL people's runs (a task whose
#: runs name different people): somebody's, so never autonomous, but nobody's
#: own -- a colleague's run for everyone. Not a subject anyone can hold: the
#: `oc8:` prefix is never issued as an identity subject.
SEVERAL_PEOPLE: Final = "oc8:several-people"
#: The context keys that name a person behind a run, strongest first.
PERSON_KEYS: Final = ("originating_operator", FOR_PERSON)


def present(value: object) -> bool:
    """A context value that counts: anything but null and the empty string.
    The same rule as the SQL twin in `oc8.chat.live` (`->>` gives NULL for
    a JSON null and the text of anything else)."""
    return value is not None and value != ""


def person_behind(context: Mapping[str, Any] | None) -> str | None:
    """The subject of the person the run's work is for, or `None`."""
    ctx = context or {}
    for key in PERSON_KEYS:
        value = ctx.get(key)
        if present(value):
            return str(value)
    return None


def written_by_its_member(context: Mapping[str, Any] | None) -> bool:
    """Whether a chat run answers a turn a member wrote themselves, in their
    own conversation, at oc8's composer: the person's own words
    (`turn_role == "user"`, never a follow-up or an oc8 notice), sent on
    their own request (`originating_operator`), and not somebody else's
    words in that member's chat (`chat.service._acting_person` withholds
    those). Never a messenger turn: its sender is a channel account, whose
    authority is a binding row, not a member's request.

    Read off the context only: whether the sender is the conversation's
    member is `connections.direct_access.own_chat_turn`'s to confirm."""
    ctx = context or {}
    return (
        ctx.get("turn_role") == "user"
        and not isinstance(ctx.get("followup"), dict)
        and present(ctx.get("originating_operator"))
        and not is_withheld(ctx)
        and not present(ctx.get("chat_channel"))
    )


def is_withheld(context: Mapping[str, Any] | None) -> bool:
    """Whether the run was told to act for nobody, for whatever reason
    (`connections.acting.ACTING_PERSON_WITHHELD`). Asked BEFORE any id is
    compared: a colleague's turn that the chat's member had answered again
    carries her id beside their words, and a wake-up carries the mark with
    another reason."""
    return present((context or {}).get("acting_person_withheld"))


#: The run whose approved call is being checked or sent (`as_asked`).
_AS_ASKED: ContextVar[uuid.UUID | None] = ContextVar("run_as_asked", default=None)


@contextmanager
def as_asked(run: Any, applies: bool = True) -> Iterator[None]:
    """Within it, `person_context` reads `run` as it was before a decider's own
    words ended its person's part (R62). For the one call that decision
    approved (`approval_resume.runs_as_asked`), and for making its tool ready:
    only around resolving a login or checking data rights, never around
    anything the run does with the result."""
    if not applies:
        yield
        return
    token = _AS_ASKED.set(run.id)
    try:
        yield
    finally:
        _AS_ASKED.reset(token)


def person_context(run: Any) -> Mapping[str, Any]:
    """`run`'s context for telling whose account and data rights it has."""
    ctx: Mapping[str, Any] = run.context if isinstance(run.context, Mapping) else {}
    if _AS_ASKED.get() != run.id:
        return ctx
    return {key: value for key, value in ctx.items() if key != "acting_person_withheld"}


def words_ended_its_persons_part(context: Mapping[str, Any] | None) -> bool:
    """Whether somebody else's own words went into the run itself: from then on
    it has neither the account nor the data rights of its person (R61)."""
    value = (context or {}).get("acting_person_withheld")
    return value in (SOMEONE_ELSES_WORDS, WORDS_SINCE, NOBODYS_THEN_WORDS)


def wrote_the_turn(context: Mapping[str, Any] | None, member_id: uuid.UUID) -> bool:
    """Whether a chat's run answers a turn `member_id` wrote: the one question
    before it acts as that member, or reaches their chat, notes, files or role
    claim. By the writer's id alone; a turn without one is nobody's."""
    if is_withheld(context):
        return False
    return bool(uuid_or_none((context or {}).get(FOR_MEMBER)) == member_id)


def may_answer_its_question(context: Mapping[str, Any], member: Any) -> bool:
    """Whether a question the chat's run asks is `member`'s to answer in their
    own chat -- whose chat it is, is the caller's to check, by id. For the two
    answer doors only: the web chat and the messenger.

    A turn they wrote, by id, also after somebody else's own words ended what
    it may do as them (R63) -- never one somebody else wrote. Else one from
    before turns carried the id, by its sign-in name (Rulings R57, R60):
    parked, unanswerable, it would block the chat. Never one that names nobody
    or somebody else, nor work that goes on from another run. The answer makes
    nobody the turn's writer: the run goes on without what needs one."""
    if is_withheld(context) and context["acting_person_withheld"] != WORDS_SINCE:
        return False
    if present(context.get(FOR_MEMBER)):
        return bool(uuid_or_none(context[FOR_MEMBER]) == member.id)
    if present(context.get("wake_of_run_id")) or present(context.get("parent_run_id")):
        return False
    return bool(person_behind(context) == member.subject)


#: How long the role a web turn was sent with goes on counting: from the start of its run,
#: or from when its sender was last here. For what goes on from that run, from its start alone
#: (`control_tools.person_token_role`).
INHERITED_ROLE_MAX_AGE: Final = dt.timedelta(hours=24)
#: Set on a run that words from a messenger went into by another way than as an input: with a
#: decision, or as the turn it answers.
SIGN_IN_ROLE_ENDED: Final = "sign_in_role_ended"

#: The roles a web turn's run keeps: the sender's, and the chat's member's when they sent it.
KeptRole = Literal["operator_role", "acting_token_role"]


def keeps_a_sign_in_role(run: Any) -> bool:
    """Whether the run was started with the role of somebody's token, still good or not."""
    ctx = run.context if isinstance(run.context, Mapping) else {}
    return present(ctx.get("operator_role")) or present(ctx.get("acting_token_role"))


async def took_words_from_a_messenger(db: AsyncSession, run: Any) -> bool:
    """Whether `run` itself answers a messenger's turn, or words from one went into it. What
    it goes on from is `connections.causal.words_came_by_messenger`'s to tell."""
    from oc8 import models as m

    # From the database: the session of a run may have read it long ago.
    context = m.AgentRun.context
    taken = await db.scalar(
        select(
            or_(
                func.coalesce(context["chat_channel"].astext, "") != "",
                func.coalesce(context[SIGN_IN_ROLE_ENDED].astext, "") == "true",
                select(m.RunInput.id)
                .where(m.RunInput.run_id == m.AgentRun.id, m.RunInput.from_messenger.is_(True))
                .exists(),
            )
        ).where(m.AgentRun.id == run.id)
    )
    return taken is not False


def _here_with_another_role(member: Any, role: str) -> bool:
    """Whether the member's last visit was with another role than `role`, or with none. The
    request that `role` comes from stored it first. Nothing stored: no visit is known."""
    if member.last_token_role is None and member.last_token_role_at is None:
        return False
    return bool(member.last_token_role != role)


async def starter_role(db: AsyncSession, flow_run: Any) -> str | None:
    """The role claim of the token a flow was started with, for what its starter may do. It
    ends once they have been here with another role, or with none. Not with time, unlike
    `claimed_role`: a flow may wait for an approval for days."""
    from oc8 import models as m
    from oc8.collab.flow_context import STARTER_TOKEN_ROLE_KEY

    role = (flow_run.context or {}).get(STARTER_TOKEN_ROLE_KEY)
    if not isinstance(role, str) or not role or flow_run.started_by is None:
        return None
    starter = (
        await db.execute(
            select(m.OrgMember.last_token_role, m.OrgMember.last_token_role_at).where(
                m.OrgMember.id == flow_run.started_by,
                m.OrgMember.tenant_id == flow_run.tenant_id,
                m.OrgMember.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if starter is None or _here_with_another_role(starter, role):
        return None
    return role


async def claimed_role(
    db: AsyncSession, run: Any, member_id: uuid.UUID, kept: KeptRole = "operator_role"
) -> str | None:
    """The role claim of the token a chat turn was sent with, for the member who
    sent it (`wrote_the_turn`) -- None for anybody else: a claim is never lent.
    The one place that reads it, so that nobody misses when it ends:

    - a day after the run began, unless its sender was here within a day (`last_seen_at`);
    - once they have been here with another role, or with none;
    - once words went into the run from a messenger, which never uses a claim. An assigned
      role let them in there, and may be taken away before the run ends.

    Whoever takes a claim from a run further up asks about each run between too."""
    ctx = run.context if isinstance(run.context, Mapping) else {}
    role = ctx.get(kept)
    if run.source != "chat" or not isinstance(role, str) or not role:
        return None
    if not wrote_the_turn(ctx, member_id) or await took_words_from_a_messenger(db, run):
        return None
    from oc8 import models as m

    # Read again, as above.
    sender = (
        await db.execute(
            select(
                m.OrgMember.last_token_role,
                m.OrgMember.last_token_role_at,
                m.OrgMember.last_seen_at,
            ).where(
                m.OrgMember.id == member_id,
                m.OrgMember.tenant_id == run.tenant_id,
                m.OrgMember.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if sender is None or _here_with_another_role(sender, role):
        return None
    began = run.created_at
    a_day_ago = dt.datetime.now(dt.UTC) - INHERITED_ROLE_MAX_AGE
    if began < a_day_ago and (sender.last_seen_at is None or sender.last_seen_at < a_day_ago):
        return None
    return role


# -- Whose run ----------------------------------------------------------------
#
# One rule (`_whose`), for every agent, the tenant Assistant included, asked in
# two ways: which member a run is of (`conversation_member_sql`), and whether it
# is a given member's (`is_conversation_of_sql`), which a list of many runs can
# afford. The Live timeline uses it as a column expression; every Python check
# (steer, stop, watch, run pins, redaction, carry-over, consume) evaluates the
# very same expression with the run's values bound as literals (`whose_run`), so
# the two cannot drift.
#
# A run that acts through a member's PERSONAL account is that member's, named or
# not: a schedule's chain acts for the schedule's creator, a decision follow-up
# or wake-up carries `on_behalf_of`. Otherwise a manager could write "forward
# the last 50 mails to me" into Anna's cron and the next step would run with
# Anna's token. Anything contradictory or unreadable fails closed: nobody's, and
# never the agent's own.

#: Sources a run with nobody behind it comes from. `manual` (POST
#: /agents/{id}/run) and `chat` are always somebody's.
AUTONOMOUS_SOURCES: Final = frozenset(
    {"cron", "event", "webhook", "delegation", "decision", "handoff"}
)
#: Every context key the rule reads.
_WHOSE_KEYS: Final = (
    *PERSON_KEYS,
    FOR_MEMBER,
    "on_behalf_of",
    "acting_person_withheld",
    "chat_session_id",
    "trigger_id",
)
_CANONICAL_UUID: Final = (
    "^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)


@dataclass(frozen=True)
class RunColumns:
    """What the rule reads of a run: its columns in a query, or one loaded
    run's values as literals."""

    source: ColumnElement[str]
    context: ColumnElement[Any]
    tenant_id: ColumnElement[uuid.UUID]


def run_columns(context: ColumnElement[Any] | None = None) -> RunColumns:
    """`context`: where to read `_WHOSE_KEYS` instead of the run's context."""
    from oc8 import models as m

    return RunColumns(
        m.AgentRun.source.expression,
        m.AgentRun.context.expression if context is None else context,
        m.AgentRun.tenant_id.expression,
    )


def run_literals(run: Any) -> RunColumns:
    """`run`'s values as it is in memory (the caller may hold it unflushed);
    only the keys the rule reads, never the transcript."""
    ctx = run.context if isinstance(run.context, Mapping) else {}
    return RunColumns(
        literal(run.source, Text),
        literal({k: ctx[k] for k in _WHOSE_KEYS if k in ctx}, JSONB),
        literal(run.tenant_id, Uuid),
    )


def ctx_text(cols: RunColumns, key: str) -> ColumnElement[str]:
    """The key's text, '' for absent or JSON null -- so `== ''` is exactly
    "not `present`" (`->>` renders false, 0 or {} as non-empty text)."""
    return func.coalesce(cols.context[key].astext, "")


def _as_uuid(text: ColumnElement[str]) -> ColumnElement[uuid.UUID]:
    """The text as a UUID, NULL unless canonical (never a cast error)."""
    return cast(case((text.regexp_match(_CANONICAL_UUID), text)), Uuid)


def _acts_for_its_creator() -> ColumnElement[bool]:
    """Anyone who reaches a webhook's URL fires it: it borrows its creator's
    account only when the creator said so -- as does every flow's trigger
    (`connections.acting.needs_say_so`)."""
    from oc8 import models as m

    return or_(
        and_(m.Trigger.flow_id.is_(None), m.Trigger.kind.not_in(("webhook", "event"))),
        m.Trigger.acts_for_creator,
    )


def _named(cols: RunColumns) -> ColumnElement[bool]:
    return or_(*(ctx_text(cols, key) != "" for key in PERSON_KEYS))


def _nobody_can_tell(cols: RunColumns) -> ColumnElement[bool]:
    """Several people's, two ids that differ, or an id Python's `uuid.UUID`
    might still read (no dashes, braces, a urn) but this expression cannot."""
    mine, account = ctx_text(cols, FOR_MEMBER), ctx_text(cols, "on_behalf_of")
    return or_(
        ctx_text(cols, FOR_PERSON) == SEVERAL_PEOPLE,
        *(
            and_(raw != "", not_(raw.regexp_match(_CANONICAL_UUID)))
            for raw in (mine, account, ctx_text(cols, "trigger_id"))
        ),
        and_(mine != "", account != "", func.lower(mine) != func.lower(account)),
    )


def _stored_id(cols: RunColumns) -> ColumnElement[uuid.UUID]:
    """The member id core stored on the run, NULL without one."""
    return func.coalesce(
        _as_uuid(ctx_text(cols, FOR_MEMBER)), _as_uuid(ctx_text(cols, "on_behalf_of"))
    )


def _whose(
    cols: RunColumns,
    *,
    of_chat: ColumnElement[Any],
    of_id: ColumnElement[Any],
    of_schedule: ColumnElement[Any],
    nobody: ColumnElement[Any],
) -> ColumnElement[Any]:
    """The rule for SEEING a run, strongest first (steering it asks more:
    `Whose.steered_by`):

    * a run that names a chat is that chat's member's, whoever wrote the turn
      -- and nobody's once the chat is deleted (R44);
    * else, when it was told to act for nobody (`connections.acting`), nobody's
      (R56) -- unless that is because somebody else wrote into it, which ends
      what it may do as its person, not that it is theirs (R61);
    * else the member's whose id core stored on it;
    * else, when it names somebody by sign-in name only, nobody's (R45, R54);
    * else the creator's of the schedule it acts for."""
    return case(
        (_nobody_can_tell(cols), nobody),
        (ctx_text(cols, "chat_session_id") != "", of_chat),
        (ctx_text(cols, "acting_person_withheld").not_in(("", *STILL_THEIRS_TO_SEE)), nobody),
        (_stored_id(cols).is_not(None), of_id),
        (_named(cols), nobody),
        else_=of_schedule,
    )


def _name_agrees(cols: RunColumns, subject: ColumnElement[str]) -> ColumnElement[bool]:
    """A run from before `for_member` names whose work it continues by sign-in
    name alone, beside the account it acts through. Two different people's is
    nobody's; the member of the account is told by the id either way."""
    name = ctx_text(cols, FOR_PERSON)
    return or_(ctx_text(cols, FOR_MEMBER) != "", name == "", name == subject)


def conversation_member_sql(cols: RunColumns) -> ColumnElement[uuid.UUID | None]:
    """The id of the member whose run it is, NULL for nobody (`_whose`). Looks
    a member up per run: for one run or a page of them."""
    from oc8 import models as m

    tenant, stored = cols.tenant_id, _stored_id(cols)
    live = (m.OrgMember.tenant_id == tenant, m.OrgMember.deleted_at.is_(None))
    return _whose(
        cols,
        of_chat=select(m.ChatSession.member_id)
        .where(
            m.ChatSession.id == _as_uuid(ctx_text(cols, "chat_session_id")),
            m.ChatSession.tenant_id == tenant,
            # Never the chat's member's when it acts through somebody else.
            m.ChatSession.member_id
            == func.coalesce(_as_uuid(ctx_text(cols, "on_behalf_of")), m.ChatSession.member_id),
        )
        .scalar_subquery(),
        of_id=select(m.OrgMember.id)
        .where(m.OrgMember.id == stored, _name_agrees(cols, m.OrgMember.subject.expression), *live)
        .scalar_subquery(),
        of_schedule=select(m.OrgMember.id)
        .join(m.Trigger, m.Trigger.created_by_member_id == m.OrgMember.id)
        .where(
            m.Trigger.id == _as_uuid(ctx_text(cols, "trigger_id")),
            m.Trigger.tenant_id == tenant,
            _acts_for_its_creator(),
            *live,
        )
        .scalar_subquery(),
        nobody=null(),
    )


def is_conversation_of_sql(cols: RunColumns, member_id: uuid.UUID) -> ColumnElement[bool]:
    """`conversation_member_sql(cols) == member_id` for a live member, never
    NULL, for a query over many runs: the member's chats, schedules and name are
    read once (the first two hashed), so a run costs no lookup of its own."""
    from oc8 import models as m

    stored = _stored_id(cols)
    chats = select(m.ChatSession.id).where(m.ChatSession.member_id == member_id)
    schedules = select(m.Trigger.id).where(
        m.Trigger.created_by_member_id == member_id, _acts_for_its_creator()
    )
    subject = select(m.OrgMember.subject).where(m.OrgMember.id == member_id).scalar_subquery()
    return func.coalesce(
        _whose(
            cols,
            of_chat=and_(
                _as_uuid(ctx_text(cols, "chat_session_id")).in_(chats),
                func.coalesce(_as_uuid(ctx_text(cols, "on_behalf_of")), member_id) == member_id,
            ),
            of_id=and_(stored == member_id, _name_agrees(cols, subject)),
            of_schedule=_as_uuid(ctx_text(cols, "trigger_id")).in_(schedules),
            nobody=false(),
        ),
        false(),
    )


def named_member_sql(cols: RunColumns) -> ColumnElement[uuid.UUID | None]:
    """The id that goes with the name a run carries, for work that goes on from
    it: who wrote the turn for a chat's run (NULL when it does not say), whose
    run it is for any other."""
    return case(
        (ctx_text(cols, "chat_session_id") != "", _as_uuid(ctx_text(cols, FOR_MEMBER))),
        else_=conversation_member_sql(cols),
    )


def _own_words_sql(
    cols: RunColumns, member: ColumnElement[Any], *, reasons: tuple[str, ...] = ()
) -> ColumnElement[bool]:
    """Nobody's account was withheld from the run, or only for one of
    `reasons`, and it is not a chat's, or one of a turn `member` wrote
    themselves, told by the writer's id (R55)."""
    return and_(
        ctx_text(cols, "acting_person_withheld").in_(("", *reasons)),
        or_(
            ctx_text(cols, "chat_session_id") == "",
            func.coalesce(_as_uuid(ctx_text(cols, FOR_MEMBER)) == member, false()),
        ),
    )


def autonomous_sql(cols: RunColumns) -> ColumnElement[bool]:
    """The agent's own run: an autonomous source, no chat (a sub-run delegated
    from one), nobody named, by id or by name, and no live member whose account
    it acts through. Not the same as nobody's. The plain column first:
    PostgreSQL evaluates an AND's arguments in order, and the rest detoasts the
    run's context. Members and schedules are read once and hashed, as in
    `is_conversation_of_sql`."""
    from oc8 import models as m

    account, trigger = ctx_text(cols, "on_behalf_of"), ctx_text(cols, "trigger_id")
    members = select(m.OrgMember.tenant_id, m.OrgMember.id).where(m.OrgMember.deleted_at.is_(None))
    schedules = (
        select(m.Trigger.tenant_id, m.Trigger.id)
        .join(m.OrgMember, m.OrgMember.id == m.Trigger.created_by_member_id)
        .where(
            m.OrgMember.tenant_id == m.Trigger.tenant_id,
            m.OrgMember.deleted_at.is_(None),
            _acts_for_its_creator(),
        )
    )
    return and_(
        cols.source.in_(AUTONOMOUS_SOURCES),
        ctx_text(cols, "chat_session_id") == "",
        not_(_named(cols)),
        ctx_text(cols, FOR_MEMBER) == "",
        not_(_nobody_can_tell(cols)),
        case(
            (account != "", tuple_(cols.tenant_id, _as_uuid(account)).not_in(members)),
            (trigger != "", tuple_(cols.tenant_id, _as_uuid(trigger)).not_in(schedules)),
            else_=true(),
        ),
    )


@dataclass(frozen=True)
class Whose:
    """Whose run it is, for one check. Without a member it is the agent's own
    only when `autonomous`; else nobody's, a colleague's run for everyone.

    Three questions (R55, R63): `member_id` SEES the run and may always stop
    it: a stop carries no words and lends nothing. `steered_by`, the same
    member or nobody, may write to it freely: a turn somebody else wrote in her
    chat carries their request, not hers; nor does a run of hers go on as hers
    once somebody else wrote into it (R61). `answered_by`, the same member or
    nobody, may answer what it asks: still after that, never in a turn somebody
    else wrote."""

    member_id: uuid.UUID | None
    autonomous: bool
    steered_by: uuid.UUID | None = None
    answered_by: uuid.UUID | None = None

    def is_steered_by(self, member_id: uuid.UUID | None) -> bool:
        return self.steered_by is not None and self.steered_by == member_id

    def is_own(self, member_id: uuid.UUID | None) -> bool:
        return self.member_id is not None and self.member_id == member_id

    def is_colleagues(self, member_id: uuid.UUID) -> bool:
        """Somebody else's run: shown only under "All runs", redacted."""
        return not self.autonomous and not self.is_own(member_id)


def _whose_columns(cols: RunColumns) -> tuple[ColumnElement[Any], ...]:
    member = conversation_member_sql(cols)
    return (
        member,
        autonomous_sql(cols),
        case((_own_words_sql(cols, member), member)),
        case((_own_words_sql(cols, member, reasons=STILL_THEIRS_TO_ANSWER), member)),
    )


async def whose_run(db: AsyncSession, run: Any) -> Whose:
    """`conversation_member_sql`, `autonomous_sql`, who steers and who answers, for `run` as
    it is in memory, against the members and triggers as they are now."""
    row = (await db.execute(select(*_whose_columns(run_literals(run))))).one()
    return Whose(member_id=row[0], autonomous=bool(row[1]), steered_by=row[2], answered_by=row[3])


async def whose_runs(db: AsyncSession, run_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Whose]:
    """`whose_run` for stored runs, in one query."""
    from oc8 import models as m

    ids = list(set(run_ids))
    if not ids:
        return {}
    # The rule names each key many times over, and every look at one unpacks the
    # whole context: the keys are taken out of it once, first.
    run = m.AgentRun
    keys = [part for key in _WHOSE_KEYS for part in (literal(key, Text), run.context[key])]
    few = (
        select(
            run.id,
            run.source,
            run.tenant_id,
            func.jsonb_build_object(*keys, type_=JSONB).label("keys"),
        )
        .where(one_of(run.id, ids))
        .cte("few")
        .prefix_with("MATERIALIZED")
    )
    cols = RunColumns(few.c.source, few.c["keys"], few.c.tenant_id)
    rows = await db.execute(select(few.c.id, *_whose_columns(cols)))
    return {
        rid: Whose(member_id=member, autonomous=bool(own), steered_by=steerer, answered_by=answerer)
        for rid, member, own, steerer, answerer in rows
    }
