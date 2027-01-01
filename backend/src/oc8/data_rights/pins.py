"""What a chat turn's pins bring into it: `chat.context.manifest` copies the
text of what is pinned to the turn, its chat or its project, so the run holds
what the pinned work held.

A chat with Oscar is its member's alone (`copilot.privacy`), and so is a card,
a run, a responsibility or a file of it. A run of another agent that quotes one
holds that member's own data, like what their own login read: an entry
`oc8/oscar:member:<id>`. So does one that reads a file of it. Oscar's own runs
need none, and pass none on to the work he delegates, which is seen like any
other of that agent."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import ColumnElement, Text, and_, cast, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.models.triggers import HOLDS_RESTRICTED_KEY

OSCAR_SYSTEM: Final = "oc8/oscar"
#: The member of what nobody can be told from: nobody sees what quotes it.
_NOBODY: Final = uuid.UUID(int=0)


@dataclass
class Pinned:
    """The runs whose text the pins quote, and entries of their own."""

    runs: set[uuid.UUID] = field(default_factory=set)
    entries: set[str] = field(default_factory=set)
    #: Which agent read which of those (`touched.READ_BY_KEY`).
    readers: set[str] = field(default_factory=set)


def _ids(manifest: object) -> dict[str, set[uuid.UUID]]:
    found: dict[str, set[uuid.UUID]] = {}
    for entry in manifest if isinstance(manifest, list) else []:
        if isinstance(entry, Mapping) and (named := uuid_or_none(entry.get("id"))) is not None:
            found.setdefault(str(entry.get("kind")), set()).add(named)
    return found


async def _sources(
    db: AsyncSession, files: Iterable[m.FileAttachment]
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """The runs that made these files and the chats they were sent in."""
    runs: set[uuid.UUID] = set()
    chats: set[uuid.UUID] = set()
    for file in files:
        if file.owner_type == "agent_run":
            runs.add(file.owner_id)
        elif file.owner_type == "chat_message":
            message = await db.get(m.ChatMessage, file.owner_id)
            # Not sent yet: the upload names its chat.
            chats.add(message.session_id if message is not None else file.owner_id)
    return runs, chats


def _of_members(owners: Iterable[uuid.UUID | None]) -> set[str]:
    return {f"{OSCAR_SYSTEM}:member:{owner or _NOBODY}" for owner in owners}


def less_own_of(member_id: uuid.UUID, entries: Collection[str]) -> frozenset[str]:
    """`entries` without what is of the member's own chats with Oscar."""
    return frozenset(entries) - _of_members([member_id])


async def told_by_files(
    db: AsyncSession, run: m.AgentRun, files: Iterable[m.FileAttachment]
) -> set[str]:
    """The entries `run` gets for reading files of a chat with Oscar."""
    from oc8.copilot.privacy import oscar_run_members, oscar_session_members
    from oc8.data_rights.private_work import private_chats
    from oc8.data_rights.touched import PRIVATE_WORDS

    if (await db.get_one(m.Agent, run.agent_id)).is_tenant_assistant:
        return set()
    runs, chats = await _sources(db, files)
    owners = {
        *(await oscar_run_members(db, runs)).values(),
        *(await oscar_session_members(db, chats)).values(),
    }
    private = {PRIVATE_WORDS} if await private_chats(db, chats) else set()
    return _of_members(owners) | private


async def less_oscars_own(db: AsyncSession, run: m.AgentRun, entries: Collection[str]) -> set[str]:
    """`entries` as a run of Oscar's holds and hands them on: without what is
    of his chats with its own member. Any other run's, unchanged."""
    from oc8.copilot.privacy import oscar_run_members

    if not any(entry.startswith(f"{OSCAR_SYSTEM}:") for entry in entries):
        return set(entries)
    own = await oscar_run_members(db, [run.id])
    return set(entries) - _of_members(member for member in own.values() if member is not None)


async def handed_on_in_chat(
    db: AsyncSession, session_id: uuid.UUID, entries: Collection[str]
) -> set[str]:
    """`entries` of what a chat was told, as work done for it gets them: in a
    chat with Oscar, without what is of his chats with its member."""
    from oc8.copilot.privacy import oscar_session_members

    own = await oscar_session_members(db, [session_id])
    return set(entries) - _of_members(member for member in own.values() if member is not None)


async def told_by_responsibility(
    db: AsyncSession, duty: m.Responsibility, *, follow_up: uuid.UUID | None = None
) -> Pinned:
    """What the words of a responsibility bring, and those of its `follow_up`: the runs
    that wrote them, each in whichever chat of the member's. Where nobody can tell which
    run did, or it is gone, every run of theirs with Oscar that may have, and what holds
    for words of unknown origin. They count as confidential at least where even those
    runs do not say all: one is gone, or older than the marks of what a run read."""
    from oc8.data_rights.touched import (
        CONFIDENTIAL_KNOWLEDGE,
        OUTSIDE_WORDS,
        PRIVATE_WORDS,
        knowledge_there_is,
    )

    # When each was last written at the latest, by the clock that also dates the runs
    # (`last_update_at` is by the worker's).
    wrote = _wrote(duty)
    if follow_up is not None:
        planned = await db.get(m.Trigger, follow_up)
        # No run rewrites its text; what a person does is theirs.
        wrote.append(
            (planned.written_by_run_id, planned.created_at)
            if planned is not None
            else (None, duty.updated_at)
        )
    named = {run_id for run_id, _ in wrote if run_id is not None}
    there = set(await db.scalars(select(m.AgentRun.id).where(m.AgentRun.id.in_(named))))
    told, all_said = Pinned(runs=there), named == there
    unknown = [until for run_id, until in wrote if run_id not in there]
    if unknown:
        may_have, nobodys = await _oscars_runs_for(db, duty, until=max(unknown))
        told.runs |= may_have
        told.entries |= {OUTSIDE_WORDS, PRIVATE_WORDS} | await knowledge_there_is(db)
        all_said = all_said and bool(may_have) and not nobodys
    # A run that does not say this is from before 0.88.0, and maybe from before a run
    # noted what it read in a connected system (0.86.0).
    older = exists().where(
        one_of(m.AgentRun.id, told.runs), m.AgentRun.says_private_words.is_not(True)
    )
    if not all_said or await db.scalar(select(older)):
        told.entries.add(CONFIDENTIAL_KNOWLEDGE)
    return told


Wrote = tuple[uuid.UUID | None, dt.datetime]


def _wrote(duty: m.Responsibility) -> list[Wrote]:
    wrote: list[Wrote] = [(duty.created_by_run_id, duty.created_at)]
    if duty.next_step:
        wrote.append((duty.next_step_run_id, duty.updated_at))
    return wrote


async def closed_duties(
    db: AsyncSession,
    duties: Collection[m.Responsibility],
    *,
    tenant_id: uuid.UUID,
    follow_up: m.Trigger | None = None,
) -> frozenset[uuid.UUID]:
    """Those of the responsibilities with words of a run that `results.closed_runs` names, or
    with this `follow_up` of one that is. Where nobody can tell which run wrote them, or it is
    gone, any that may have counts, also one nobody can tell the member of; if there is none
    left, nothing can be told, and it is one of them while anything is blocked."""
    from oc8.connections.blocked import blocked_systems
    from oc8.data_rights.results import closed_runs

    wrote = {duty.id: _wrote(duty) for duty in duties}
    if follow_up is not None and follow_up.responsibility_id in wrote:
        wrote[follow_up.responsibility_id].append(
            (follow_up.written_by_run_id, follow_up.created_at)
        )
    named = {run_id for each in wrote.values() for run_id, _ in each if run_id is not None}
    there = set(await db.scalars(select(m.AgentRun.id).where(one_of(m.AgentRun.id, named))))
    writers: dict[uuid.UUID, set[uuid.UUID]] = {}
    untold: set[uuid.UUID] = set()
    for duty in duties:
        writers[duty.id] = {run_id for run_id, _ in wrote[duty.id] if run_id is not None}
        unknown = [until for run_id, until in wrote[duty.id] if run_id not in there]
        if unknown:
            theirs, nobodys = await _oscars_runs_for(db, duty, until=max(unknown))
            writers[duty.id] |= theirs | nobodys
            if not theirs | nobodys:
                untold.add(duty.id)
    closed = await closed_runs(db, set().union(*writers.values()), tenant_id=tenant_id)
    if untold and not await blocked_systems(db, tenant_id):
        untold = set()
    return frozenset(duty_id for duty_id, runs in writers.items() if runs & closed) | untold


async def words_restricted(
    db: AsyncSession, duty: m.Responsibility | None, wrote: Iterable[Wrote], *, chat: uuid.UUID
) -> bool:
    """Whether words that runs of Oscar's wrote for a member may hold restricted content:
    those of `duty`, or of a follow-up of it in `chat`. By the runs in `wrote`, each with
    when it wrote at the latest. Where one is not known, by those that may have been it; if
    there are none, or it was another that is gone, by whether anything restricted was ever
    near: in the chat, or without it in any run of his for the member."""
    from oc8.chat.told import restricted_runs

    wrote = list(wrote)
    named = {run_id for run_id, _ in wrote if run_id is not None}
    if await restricted_runs(db, named):
        return True
    there = set(await db.scalars(select(m.AgentRun.id).where(one_of(m.AgentRun.id, named))))
    unknown = [until for run_id, until in wrote if run_id not in there]
    if not unknown:
        return False
    may_have: set[uuid.UUID] = set()
    if duty is not None:
        hers, nobodys = await _oscars_runs_for(db, duty, until=max(unknown))
        may_have = hers | nobodys
    if await restricted_runs(db, may_have):
        return True
    if may_have and named == there:
        return False
    return await _ever_restricted(db, chat, duty)


async def followup_restricted(
    db: AsyncSession,
    duty: m.Responsibility | None,
    trigger: m.Trigger | None,
    *,
    chat: uuid.UUID,
) -> bool:
    """`words_restricted` for what a follow-up says: its text and the title of its
    responsibility. What was noted when it was planned stands for runs that are gone; one
    that is there and restricted counts all the same."""
    from oc8.chat.told import restricted_runs

    noted = (trigger.event_config or {}).get(HOLDS_RESTRICTED_KEY) if trigger is not None else None
    if trigger is not None and isinstance(noted, bool):
        planned_by = [trigger.written_by_run_id, duty.created_by_run_id if duty else None]
        return noted or bool(await restricted_runs(db, planned_by))
    nobody = (None, dt.datetime.now(dt.UTC))
    wrote: list[Wrote] = [
        (duty.created_by_run_id, duty.created_at) if duty is not None else nobody,
        (trigger.written_by_run_id, trigger.created_at) if trigger is not None else nobody,
    ]
    return await words_restricted(db, duty, wrote, chat=chat)


async def _ever_restricted(
    db: AsyncSession, chat: uuid.UUID, duty: m.Responsibility | None
) -> bool:
    from oc8.copilot.privacy import oscar_agent_ids
    from oc8.runtime.person import ctx_text, run_columns

    flagged = m.AgentRun.context["contains_restricted"].astext == "true"
    session = await db.get(m.ChatSession, chat)
    if session is not None:
        in_chat = ctx_text(run_columns(), "chat_session_id") == str(chat)
        said = exists().where(m.ChatMessage.session_id == chat, m.ChatMessage.restricted.is_(True))
        ran = exists().where(m.AgentRun.tenant_id == session.tenant_id, in_chat, flagged)
        return bool(await db.scalar(select(or_(said, ran))))
    if duty is None:
        return True
    hers, nobodys = _of_her(duty)
    of_oscar = m.AgentRun.agent_id.in_(oscar_agent_ids())
    ran = exists().where(
        m.AgentRun.tenant_id == duty.tenant_id, of_oscar, or_(hers, nobodys), flagged
    )
    return bool(await db.scalar(select(ran)))


def _of_her(duty: m.Responsibility) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Whether a run is of the member of `duty`, also in a chat that was deleted since; and
    whether it is of a deleted chat and does not say whose."""
    from oc8.runtime.person import FOR_MEMBER, ctx_text, is_conversation_of_sql, run_columns

    cols = run_columns()
    chat, writer = ctx_text(cols, "chat_session_id"), ctx_text(cols, FOR_MEMBER)
    chats = select(cast(m.ChatSession.id, Text)).where(m.ChatSession.tenant_id == duty.tenant_id)
    deleted = and_(chat != "", chat.not_in(chats))
    hers = or_(
        is_conversation_of_sql(cols, duty.member_id),
        and_(deleted, writer == str(duty.member_id)),
    )
    return hers, and_(deleted, writer == "")


async def _oscars_runs_for(
    db: AsyncSession, duty: m.Responsibility, *, until: dt.datetime
) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
    """Oscar's runs for the member of `duty`, in any chat, that were at work between when
    it was made and `until`; and those that nobody can tell the member of. Those of a chat
    that was deleted since are nobody's to see, but what they read still counts: they say
    themselves who wrote the turn."""
    from oc8.copilot.privacy import oscar_agent_ids

    hers, nobodys = _of_her(duty)
    rows = await db.execute(
        select(m.AgentRun.id, hers).where(
            m.AgentRun.tenant_id == duty.tenant_id,
            m.AgentRun.agent_id.in_(oscar_agent_ids()),
            m.AgentRun.created_at <= until,
            m.AgentRun.updated_at >= duty.created_at,
            or_(hers, nobodys),
        )
    )
    found = {run_id: of_her for run_id, of_her in rows.tuples()}
    theirs = {run_id for run_id, of_her in found.items() if of_her}
    return theirs, found.keys() - theirs


async def told_by_pins(db: AsyncSession, run: m.AgentRun) -> Pinned:
    """What the manifest of the turn `run` answers quotes, and the responsibility whose
    follow-up it is: the turn's task was written where that was planned."""
    from oc8.approvals.repo import run_behind
    from oc8.copilot.privacy import (
        oscar_agent_ids,
        oscar_run_members,
        oscar_session_members,
        oscar_task_members,
    )
    from oc8.copilot.proposed import mark_of_goals
    from oc8.data_rights.private_work import (
        PRIVATE_WORDS_KEY,
        pins_nobody_can_tell,
        private_chats,
    )
    from oc8.data_rights.touched import (
        CONFIDENTIAL_KNOWLEDGE,
        OUTSIDE_WORDS,
        PRIVATE_WORDS,
        entries_of,
        flow_mark,
        readers_of,
        runs_behind,
    )
    from oc8.runtime.approval_resume import run_of_approval

    context: Mapping[str, Any] = run.context if isinstance(run.context, Mapping) else {}
    pins = _ids(context.get("context_manifest"))
    pinned = Pinned(runs=set(pins.get("run", ())))
    if pins_nobody_can_tell(context.get("context_manifest")):
        pinned.entries.add(PRIVATE_WORDS)
    # Its name, and maybe a summary, are in the task. A restricted one is only a kind
    # there (`manifest_text`), and what is read of either is noted then.
    if any(
        isinstance(entry, Mapping) and entry.get("classification") == "confidential"
        for entry in context.get("context_manifest") or ()
    ):
        pinned.entries.add(CONFIDENTIAL_KNOWLEDGE)
    follow_up = context.get("followup")
    follow_up = follow_up if isinstance(follow_up, Mapping) else {}
    served = uuid_or_none(follow_up.get("responsibility_id"))
    if served is not None:
        pins.setdefault("responsibility", set()).add(served)
    if not pins:
        return pinned
    tenant = run.tenant_id
    chats = set(pins.get("chat_session", ()))
    #: Members of what is Oscar's, None where nobody can tell.
    owners: set[uuid.UUID | None] = set()

    if departments := pins.get("department"):
        worded = await mark_of_goals(db, tenant, departments)
        pinned.entries |= worded.entries
        pinned.readers |= worded.readers

    files = list(
        await db.scalars(
            select(m.FileAttachment).where(
                m.FileAttachment.id.in_(pins.get("file", ())), m.FileAttachment.tenant_id == tenant
            )
        )
    )
    pinned.entries = pinned.entries.union(*(entries_of(file.data_rights) for file in files))
    pinned.readers = pinned.readers.union(*(readers_of(file.data_rights) for file in files))
    made_by, sent_in = await _sources(db, files)
    pinned.runs |= made_by
    chats |= sent_in

    oscar = set(await db.scalars(oscar_agent_ids()))
    cards = list(
        await db.scalars(
            select(m.ApprovalRequest).where(
                m.ApprovalRequest.id.in_(pins.get("approval", ())),
                m.ApprovalRequest.tenant_id == tenant,
            )
        )
    )
    # What an agent is responsible for was agreed in its member's chat with Oscar.
    private = (
        bool(pins.get("responsibility"))
        or len(files) < len(pins.get("file", ()))
        or len(cards) < len(pins.get("approval", ()))
    )
    for card in cards:
        payload = card.payload or {}
        private = private or PRIVATE_WORDS_KEY in payload
        if (flow_run_id := uuid_or_none(payload.get("flow_run_id"))) is not None:
            flow_run = await db.get(m.FlowRun, flow_run_id)
            if flow_run is not None and flow_run.tenant_id == tenant:
                mark = await flow_mark(db, flow_run)
                pinned.entries |= mark.entries
                pinned.readers |= mark.readers
            else:  # gone, with whatever started it
                pinned.entries.add(OUTSIDE_WORDS)
                private = True
        raised_by = await run_of_approval(db, card)
        named = raised_by.id if raised_by is not None else uuid_or_none(payload.get("run_id"))
        if (said_by := run_behind(payload)) is not None:
            pinned.runs.add(said_by)
        direct = payload.get("direct_access")
        if isinstance(direct, Mapping):
            chat = uuid_or_none(direct.get("session_id"))
            chats |= {chat} if chat is not None else set()
        private = private or (named is None and flow_run_id is None)
        if named is not None:
            pinned.runs.add(named)
        elif card.task_id is not None and card.agent_id in oscar:
            # Without a task it is a used-up budget's: figures only.
            tasks = await oscar_task_members(db, [card.task_id])
            owners.add(tasks.get(card.task_id))

    of_duties: set[uuid.UUID] = set()
    for duty in await db.scalars(
        select(m.Responsibility).where(
            m.Responsibility.id.in_(pins.get("responsibility", ())),
            m.Responsibility.tenant_id == tenant,
        )
    ):
        owners.add(duty.member_id)
        planned = uuid_or_none(follow_up.get("trigger_id")) if duty.id == served else None
        told = await told_by_responsibility(db, duty, follow_up=planned)
        of_duties |= told.runs
        pinned.entries |= told.entries
    if sessions := pins.get("chat_session"):
        behind = await runs_behind(
            db, m.ChatMessage.session_id.in_(sessions), m.ChatMessage.tenant_id == tenant
        )
        pinned.runs |= set(behind.values())
    if private or await private_chats(db, chats):
        pinned.entries.add(PRIVATE_WORDS)
    owners |= set((await oscar_run_members(db, pinned.runs)).values())
    # What these wrote is of the member it was written for, added above, also when its
    # chat was deleted since and the run is nobody's by now. Never less than whose it is.
    wrote = await oscar_run_members(db, of_duties)
    owners |= {member for member in wrote.values() if member is not None}
    pinned.runs |= of_duties
    owners |= set((await oscar_session_members(db, chats)).values())
    if run.agent_id not in oscar:
        pinned.entries |= _of_members(owners)
    return pinned
