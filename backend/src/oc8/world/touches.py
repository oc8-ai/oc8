"""What agents and people did to the records on the map.

A touch says that a run read or changed a record, on the map or not. Events are
made from what is stored (touches, decided approvals, tasks, handoffs), always
by the same functions: at once for a record the map knows, else when its source
delivers it (`attach_history`). Making them again changes nothing.

Nothing here waits for a row somebody holds, and at most `_LOCK_WAIT` for the
same event in another's commit: such events are left out. Those of a run at work
come with its next notes or its end. What is still missing after the end, or was
not seen as a record came in the same moment, the housekeeping makes
(`make_up_events`).

Of a call only which record it named is kept, never what was sent or answered.
Nothing is kept of work that is one person's own (`_shared`). An event carries
everything its run had read; a run that is gone can tell no more, and its
touches make no events.

Notes are taken aside (`_aside`): a fault costs the note, never the call. They
are staged on the session, each with what its run had read by then, and written
as the transaction commits (`_on_before_commit`, as `audit.chain` does it): a new
row locks the connection and the record it names, and an engine's whole leg is
one transaction, which nobody who edits either must wait for.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any, Final, Literal

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    bindparam,
    case,
    event,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction, aliased, defer, load_only
from sqlalchemy.util import await_only

from oc8 import models as m
from oc8.agent.bulk_calls import created_in, record_identities, stands_for
from oc8.agent.rehearsal import is_rehearsal
from oc8.agent.tool_idempotency import ALREADY_DONE, REPLAY_NOTE, kept_under
from oc8.agent.tool_routing import qualified
from oc8.agent.tool_semantics import record_ids
from oc8.approvals.repo import (
    decided_tool_cards,
    is_member_owned,
    pending_tool_cards,
    tool_cards_decided_after,
)
from oc8.authz.pdp import classifies, required_right
from oc8.authz.scope import DecisionActor
from oc8.capas.manifest import BULK_TOOLS
from oc8.chat.temporary import TEMPORARY_CHAT_KEY, in_temporary_chat
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.connections.causal import causal_ancestors
from oc8.data_rights.decide import login_key
from oc8.data_rights.private_work import PRIVATE_WORDS_KEY
from oc8.data_rights.touched import (
    AREAS_KEY,
    COLLEAGUES,
    READ_BY_KEY,
    UNASKED_KEY,
    Mark,
    chain_up,
    entries_of,
    flow_agent_runs,
    goes_on_from_none,
    handed_to,
    is_unasked,
    named_runs,
    readers_of,
    run_mark,
    stored_mark,
    system_key,
    without_private_words,
)
from oc8.db.lists import one_of
from oc8.db.savepoints import contained, rolled_back_by, staged_inside
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, DEPARTMENT_KIND_STANDARD
from oc8.runtime.states import TERMINAL, RunState
from oc8.runtime.step_record import CHANGED_NOTHING_KEY
from oc8.world.retention import KEPT_FOR
from oc8.world.sources import mapped, place_of

logger = logging.getLogger(__name__)

#: How many held calls at a thing are looked at: where those of a run go costs a few
#: statements for each run.
MOST_WAITING: Final = 20

#: `WorldEvent.what` of what agents and people did, beside the codes a source
#: declares (`contract.EventCode`).
WorkCode = Literal[
    "agent_changed",
    "agent_created",
    "approved",
    "rejected",
    "task_done",
    "task_failed",
    "handed_over",
]
Action = Literal["read", "changed", "created"]
#: A record as its system names it: the kind, and the id.
Record = tuple[str, str]
Event = dict[str, Any]

#: How far back the work done before there was a map is looked at.
BACKFILL: Final = dt.timedelta(days=90)
#: In a decided card's payload: the place its call would have gone to. A refused
#: call never went anywhere, so nothing else could say it later.
PLACE_KEY: Final = "world_place"
#: In an organisation's settings: when its earlier work was added.
BACKFILLED_KEY: Final = "world_touches_backfilled_at"
#: There, too, until then: the last run looked at.
_BACKFILL_AFTER_KEY: Final = "world_touches_backfill_after"

_LOCK_WAIT: Final = "500ms"
_CHUNK: Final = 500
_RUNS_AT_ONCE: Final = 50
#: What one tick of the housekeeping adds at most; other sweeps wait for it.
_RUNS_A_TICK: Final = 200
_SECONDS_A_TICK: Final = 5.0
#: How far back a tick makes up for events: always, and after a restart.
_AT_LEAST: Final = dt.timedelta(hours=1)
_AFTER_RESTART: Final = dt.timedelta(hours=24)
#: What was at hand at the last full look may have been committed later.
_OVERLAP: Final = dt.timedelta(minutes=10)
#: Seconds until an organisation without a mapped system is looked at again.
_LOOK_AGAIN: Final = 3600.0
#: How often work may have been handed on before nobody follows it any more.
_HANDED_ON: Final = 12
_STAGED_KEY: Final = "oc8_world_notes"
_ENDED: Final = tuple(state.value for state in TERMINAL)
_TASK_EVENTS: Final[Mapping[str, WorkCode]] = {
    "done": "task_done",
    "failed": "task_failed",
    "budget_exceeded": "task_failed",
}
_ERROR: Final = "ERROR:"
_MARK_KEYS: Final = (AREAS_KEY, READ_BY_KEY, UNASKED_KEY)


# --------------------------------------------------------------- what is noted


@dataclass(frozen=True)
class _Called:
    """What a call did to which records, and what its run had read by then."""

    run_id: uuid.UUID
    connection_id: uuid.UUID
    touches: Sequence[dict[str, Any]]
    mark: dict[str, Any] | None


@dataclass(frozen=True)
class _Decided:
    tenant_id: uuid.UUID
    card_id: uuid.UUID


@dataclass(frozen=True)
class _Ended:
    tenant_id: uuid.UUID
    run_id: uuid.UUID
    task_id: uuid.UUID


@dataclass(frozen=True)
class _HandedOver:
    handoff_id: uuid.UUID


_Note = _Called | _Decided | _Ended | _HandedOver


async def note_touch(
    db: AsyncSession,
    *,
    run: m.AgentRun | None,
    conn: m.McpConnection | None,
    login: uuid.UUID | None,
    tool: str,
    arguments: Mapping[str, Any],
    result: str,
) -> None:
    """After a call that reached its system, in the run's transaction. `tool` by
    its real name; `login`: the one it ran on (`decide.login_key`); `result` as
    it came, before anything was added to it. Never raises."""
    if run is None or conn is None or login is None:
        return
    try:
        system = _System.of(conn)
        records = system.touched(tool, arguments, result) if system is not None else []
        if not records:
            return
        async with _aside(db):
            if not await _shared(db, run):
                return
            place = await _place(db, conn, login)
            mark = await mark_now(db, run.id)
        if place is not None:
            now = dt.datetime.now(dt.UTC)
            touches = [_touch(run, conn, login, place, *record, now) for record in records]
            _stage(db, _Called(run.id, conn.id, touches, mark))
    except Exception as exc:
        _missed("a touch", exc)


async def note_decision(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """After a person decided a held call, in that transaction. Never raises."""
    try:
        async with _aside(db):
            place = await _place_of_held(db, approval)
            if place is None:
                return
            # On its own: without it `attach_history` could not make up for an
            # event that is lost.
            approval.payload = {**approval.payload, PLACE_KEY: place}
            await db.flush()
        _stage(db, _Decided(approval.tenant_id, approval.id))
    except Exception as exc:
        _missed("a decision", exc)


async def note_run_ended(db: AsyncSession, run: m.AgentRun) -> None:
    """After a run ended and its task with it: what became of the task, and of
    the calls people approved. Never raises."""
    if run.task_id is not None:
        _stage(db, _Ended(run.tenant_id, run.id, run.task_id))


async def note_handoff(db: AsyncSession, handoff: m.Handoff) -> None:
    """After a handoff was made. Never raises."""
    if handoff.source_task_id is not None:
        _stage(db, _HandedOver(handoff.id))


async def attach_history(db: AsyncSession, refs: Collection[m.WorldRef]) -> None:
    """The events of `refs`, as far as they are missing: for every record a
    source delivers, new or not. A run that was not through when the record came
    could not see it, nor could the record's delivery see that run's touches.

    Called last in the page's transaction, after `rejoin`: it holds the runs it
    tells of until the commit, and they cannot end meanwhile. Never raises."""
    await db.flush()
    ids = [ref.id for ref in refs]
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start : start + _CHUNK]
        await _tried("the history of a record", db, partial(_attach, db, chunk))


async def _attach(db: AsyncSession, refs: Sequence[uuid.UUID]) -> None:
    of_refs = one_of(m.WorldRef.id, refs)
    events: list[Event] = []
    creators: list[uuid.UUID] = []
    # Most pages have none.
    query = _of_touches().with_only_columns(m.WorldTouch.id).where(of_refs).limit(1)
    if await db.scalar(query) is not None:
        events += await _changes(db, of_refs)
        events += await _tasks(db, of_refs)
        events += await _handoffs(db, of_refs)
        created = _of_touches().where(m.WorldTouch.action == "created", of_refs)
        creators += await db.scalars(created.with_only_columns(m.AgentRun.id).distinct())
    cards = await _cards_naming(db, refs, creators)
    events += await _decisions(db, cards, only=frozenset(refs))
    await _store(db, events)


@asynccontextmanager
async def _aside(db: AsyncSession) -> AsyncIterator[None]:
    """In a savepoint, and waiting for no one: whoever empties a source or holds
    the run must not stop the agent."""
    async with contained(db):
        before = await db.scalar(select(func.current_setting("lock_timeout")))
        await db.execute(select(func.set_config("lock_timeout", _LOCK_WAIT, True)))
        yield
        await db.execute(select(func.set_config("lock_timeout", before, True)))


@dataclass(frozen=True)
class _Staged:
    db: AsyncSession
    note: _Note
    #: The innermost savepoint open then: its rollback takes the note along.
    scope: SessionTransaction | None


def _stage(db: AsyncSession, note: _Note) -> None:
    sync = db.sync_session
    staged: list[_Staged] = sync.info.setdefault(_STAGED_KEY, [])
    staged.append(_Staged(db, note, sync.get_nested_transaction()))


# Before `audit.chain`'s: nobody who writes to the audit trail waits for a note.
@event.listens_for(Session, "before_commit", insert=True)
def _on_before_commit(session: Session) -> None:
    # Also fires when a savepoint is released, which is not the commit.
    if session.in_nested_transaction():
        return
    staged: list[_Staged] = session.info.pop(_STAGED_KEY, [])
    if staged:
        # The caller's own rows first: a fault of theirs is theirs to see.
        session.flush()
        await_only(_write(staged[0].db, [one.note for one in staged]))


@event.listens_for(Session, "after_soft_rollback")
def _drop_rolled_back(session: Session, previous_transaction: SessionTransaction) -> None:
    if staged := session.info.get(_STAGED_KEY):
        rolled_back = rolled_back_by(previous_transaction)
        staged[:] = [one for one in staged if not staged_inside(one.scope, rolled_back)]


@event.listens_for(Session, "after_transaction_end")
def _drop_at_the_end(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        session.info.pop(_STAGED_KEY, None)


async def _write(db: AsyncSession, notes: Sequence[_Note]) -> None:
    """Never raises. Each step by itself: what cannot be told now is made up for
    (`make_up_events`), as long as the touch is kept. Everything its
    runs did so far is told, not this leg only: a record delivered during a leg
    could not be told of the earlier ones."""
    kept: list[_Called] = []
    called = [note for note in notes if isinstance(note, _Called)]
    for connection_id in dict.fromkeys(note.connection_id for note in called):
        there = [note for note in called if note.connection_id == connection_id]
        rows = [touch for note in there for touch in note.touches]
        if await _tried("a touch", db, partial(db.execute, insert(m.WorldTouch), rows)):
            kept += there
    marks = {touch["id"]: note.mark for note in kept for touch in note.touches}
    if called:
        runs = list(dict.fromkeys(note.run_id for note in called))

        async def changes() -> None:
            await _store(db, await _changes(db, one_of(m.AgentRun.id, runs), marks=marks))

        async def outcomes() -> None:
            if await _is_mapped(db):
                tenant_id = called[0].touches[0]["tenant_id"]
                cards = await decided_tool_cards(db, tenant_id=tenant_id, run_ids=runs)
                await _store(db, await _decisions(db, cards, marks=marks))

        await _tried("a change", db, changes)
        await _tried("what came of a decision", db, outcomes)
    for note in notes:
        if not isinstance(note, _Called):
            await _tried("an event", db, partial(_tell, db, note))


async def _tell(db: AsyncSession, note: _Decided | _Ended | _HandedOver) -> None:
    if isinstance(note, _HandedOver):
        await _store(db, await _handoffs(db, m.Handoff.id == note.handoff_id))
    elif await _is_mapped(db):
        await _tell_all(db, [note])


async def _tell_all(db: AsyncSession, notes: Sequence[_Decided | _Ended]) -> None:
    """Of one organisation. Asked for all at once: a tick has many."""
    if not notes:
        return
    ended = [note for note in notes if isinstance(note, _Ended)]
    events = await _events_of_ended(db, ended)
    cards = await decided_tool_cards(
        db,
        tenant_id=notes[0].tenant_id,
        run_ids=[note.run_id for note in ended],
        card_ids=[note.card_id for note in notes if isinstance(note, _Decided)],
    )
    await _store(db, events + await _decisions(db, cards))


async def _events_of_ended(db: AsyncSession, notes: Sequence[_Ended]) -> list[Event]:
    # Looked up once: runs have no index by task.
    of_tasks = one_of(m.AgentRun.task_id, {note.task_id for note in notes})
    runs = list(await db.scalars(select(m.AgentRun.id).where(of_tasks)))
    of_runs = one_of(m.AgentRun.id, runs)
    return [
        *await _changes(db, of_runs),
        *await _tasks(db, of_runs),
        *await _handoffs(db, of_runs),
    ]


async def _tried(what: str, db: AsyncSession, step: Callable[[], Awaitable[Any]]) -> bool:
    try:
        async with _aside(db):
            await step()
    except Exception as exc:
        _missed(what, exc)
        return False
    return True


def _missed(what: str, exc: Exception) -> None:
    # The type only: a message may quote the call.
    logger.warning("%s was not noted for the map: %s", what, type(exc).__name__)


# --------------------------------------------------- which records a call names


@dataclass(frozen=True)
class _System:
    """What the manifest on disk says of a connection's tools."""

    name: str
    config: Mapping[str, Any]
    scopes: Mapping[str, Any]

    @classmethod
    def of(cls, conn: m.McpConnection) -> _System | None:
        """None: its records are on no map. Another capa's ids may be anything,
        a phone number say."""
        found = mapped(conn)
        if found is None or not isinstance(found[0].scopes, dict):
            return None
        return cls(conn.name, found[0].config, found[0].scopes)

    @property
    def focus(self) -> dict[str, Any] | None:
        spec = self.config.get("focus_spec")
        return spec if isinstance(spec, dict) else None

    @property
    def id_fields(self) -> list[str]:
        return [str(name) for name in (self.focus or {}).get("id_fields") or ()]

    @property
    def bulk_names(self) -> list[str]:
        """What a card may call the tools for several records."""
        tools = self.config.get(BULK_TOOLS) or {}
        return [name for tool in tools for name in (tool, qualified(self.name, tool))]

    def real(self, name: str) -> str:
        """The tool's own name, whichever one the model was given."""
        tools = (tool for names in self.scopes.values() for tool in names)
        return next((tool for tool in tools if qualified(self.name, tool) == name), name)

    def reads(self, tool: str) -> bool:
        return required_right(tool, self.scopes) == "read"

    def named(self, tool: str, arguments: Mapping[str, Any]) -> tuple[Record, ...]:
        if not classifies(tool, self.scopes):
            return ()
        return record_identities(tool, arguments, self.focus, self.config)

    def touched(
        self, tool: str, arguments: Mapping[str, Any], result: str
    ) -> list[tuple[str, str, Action]]:
        answer = result.removeprefix(_ERROR)
        # A bulk call that stopped half way names the records it had done by then.
        stopped = answer != result
        if stopped and (self.reads(tool) or stands_for(self.config, tool) is None):
            return []
        if named := self.named(tool, arguments):
            action: Action = "read" if self.reads(tool) else "changed"
            done = record_ids(answer, self.focus) if stopped else [ref for _, ref in named]
            return [(entity, ref, action) for entity, ref in named if ref in done]
        if self.reads(tool) or not classifies(tool, self.scopes):
            return []
        created = created_in(
            tool, arguments, self.focus, self.config, result=answer, stopped=stopped
        )
        return [(entity, ref, "created") for entity, ref in created]


def one_record(
    conn: m.McpConnection, tool: str, arguments: Mapping[str, Any], result: str
) -> Record | None:
    """The one record that a call which worked read, changed or made, also one whose
    earlier result came again. None: an error, a list, several, or of no map."""
    if result.startswith((_ERROR, ALREADY_DONE)):
        return None
    system = _System.of(conn)
    answer = result.partition(f"\n\n{REPLAY_NOTE}")[0]
    touched = system.touched(tool, arguments, answer) if system is not None else []
    return touched[0][:2] if len(touched) == 1 else None


async def place_of_call(
    db: AsyncSession, conn: m.McpConnection, login: uuid.UUID
) -> tuple[str, str] | None:
    """The system and place an id of a call means that ran on `login`
    (`decide.login_key`). None: not known."""
    place = await _place(db, conn, login)
    return (system_key(conn), place) if place is not None else None


def _touch(
    run: m.AgentRun,
    conn: m.McpConnection,
    login: uuid.UUID,
    place: str,
    entity: str,
    record_id: str,
    action: Action,
    at: dt.datetime,
) -> dict[str, Any]:
    return {
        "id": uuid.uuid4(),
        "tenant_id": run.tenant_id,
        "run_id": run.id,
        "connection_id": conn.id,
        "login_key": login,
        "target": place,
        "entity": entity,
        "record_id": record_id,
        "action": action,
        "at": at,
    }


async def _shared(db: AsyncSession, run: m.AgentRun) -> bool:
    """Whether the run's work is the organisation's: no test run, and none of the
    agents it works for, however it was handed on, is a member's own or the
    assistant, whose chats are private. Not when nobody can tell."""
    if is_rehearsal(run):
        return False
    context = m.AgentRun.context
    agents: set[uuid.UUID] = set()
    chats: set[tuple[str | None, bool]] = set()
    runs, flows, seen = {run.id}, set[uuid.UUID](), set[uuid.UUID]()
    for _ in range(_HANDED_ON):
        seen |= runs | flows
        chain = chain_up(one_of(m.AgentRun.id, runs))
        rows = await db.execute(
            select(
                chain.c.owner,
                m.AgentRun.id,
                m.AgentRun.agent_id,
                goes_on_from_none().label("top"),
                context["chat_session_id"].astext.label("chat"),
                context[TEMPORARY_CHAT_KEY].astext.label("temporary"),
                context[FLOW_ROOT_KEY].astext.label("flow"),
                (m.AgentRun.source == "handoff").label("handed"),
            ).join(m.AgentRun, m.AgentRun.id == chain.c.at)
        )
        links = rows.all()
        if {link.owner for link in links if link.top} != runs:
            return False
        agents |= {link.agent_id for link in links}
        chats |= {(link.chat, link.temporary == "true") for link in links}
        behind = await _behind_flows(db, flows)
        if behind is None:
            return False
        runs, flows = behind
        flows |= {flow for link in links if (flow := uuid_or_none(link.flow)) is not None}
        for run_id in {link.id for link in links if link.handed}:
            behind = await _handed_by(db, run_id)
            if behind is None:
                return False
            runs, flows = runs | behind[0], flows | behind[1]
        runs, flows = runs - seen, flows - seen
        if not runs and not flows:
            break
    else:
        return False
    asked = select(m.ChatSession.agent_id).where(
        one_of(m.ChatSession.id, {uuid_or_none(chat) for chat, _ in chats} - {None})
    )
    private = (
        select(m.Agent.id)
        .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
        .where(
            or_(one_of(m.Agent.id, agents), m.Agent.id.in_(asked)),
            or_(
                m.Agent.is_tenant_assistant,
                m.Department.kind.is_distinct_from(DEPARTMENT_KIND_STANDARD),
            ),
        )
    )
    if await db.scalar(private.limit(1)) is not None:
        return False
    for chat, temporary in chats:
        if await in_temporary_chat(db, {"chat_session_id": chat, TEMPORARY_CHAT_KEY: temporary}):
            return False
    return True


_Behind = tuple[set[uuid.UUID], set[uuid.UUID]]


async def _handed_by(db: AsyncSession, run_id: uuid.UUID) -> _Behind | None:
    """The runs and flow runs that handed the run its work. None: gone."""
    run = await db.get_one(m.AgentRun, run_id)
    runs, flows = await handed_to(db, run)
    if run.source == "handoff":
        of_run = m.Handoff.target_task_id == run.task_id
        tasks = list(await db.scalars(select(m.Handoff.source_task_id).where(of_run)))
        if not tasks or (any(tasks) and not runs):
            return None
    return set(runs), set(flows)


async def _behind_flows(db: AsyncSession, flows: Collection[uuid.UUID]) -> _Behind | None:
    """The runs and flow runs whose ending started these flow runs, and the runs
    of their stages and items: a member's own agent may be one, and the later
    ones are told what it found. A named run that is gone is among them. None:
    a flow run is gone."""
    from oc8.collab.flow_finished import AGENT_RUN_FINISHED, run_behind

    if not flows:
        return set(), set()
    of_flows = one_of(m.FlowRun.id, flows)
    flow_runs = list(await db.scalars(select(m.FlowRun).where(of_flows)))
    if len(flow_runs) != len(flows):
        return None
    runs: set[uuid.UUID] = set()
    started_by: set[uuid.UUID] = set()
    for flow_run in flow_runs:
        its_own = await flow_agent_runs(db, flow_run) | named_runs(flow_run.context or {})
        runs |= {run_id for run_id in its_own if run_id is not None}
        if (behind := run_behind(flow_run.trigger_key)) is not None:
            (runs if behind[0] == AGENT_RUN_FINISHED else started_by).add(behind[1])
    return runs, started_by


async def _place(
    db: AsyncSession,
    conn: m.McpConnection,
    login: uuid.UUID,
    *,
    unchanged_since: dt.datetime | None = None,
) -> str | None:
    """Where the login leads. None: not known, as the connection's own settings
    are no login, or as it was changed since (without a time: since this
    transaction began, which is before the call's session was opened)."""
    since = unchanged_since or func.now()
    for kind in (m.Credential, m.OAuthConnection):
        found: m.Credential | m.OAuthConnection | None = await db.scalar(
            select(kind)
            .where(kind.id == login, kind.tenant_id == conn.tenant_id, kind.updated_at <= since)
            .execution_options(populate_existing=True)
        )
        if found is not None:
            return place_of(conn, found)
    return None


# ----------------------------------------------------------- events of touches


async def mark_now(db: AsyncSession, run_id: uuid.UUID) -> dict[str, Any] | None:
    """What the run has read up to now, for what it leaves behind to carry."""
    mark = run_mark()
    read = select(*(mark[key].label(key) for key in _MARK_KEYS)).where(m.AgentRun.id == run_id)
    return _mark_in((await db.execute(read)).one())


def _mark_in(run: Any) -> dict[str, Any] | None:
    """What the queried run had read."""
    return stored_mark({key: getattr(run, key) for key in _MARK_KEYS})


def _of_touches(*columns: Any) -> Select[Any]:
    """Touches with the record on the map that they are of, and their run."""
    mark = run_mark()
    source, ref, touch = m.WorldSource, m.WorldRef, m.WorldTouch
    return (
        select(
            ref.id.label("ref_id"),
            ref.source_id,
            ref.entity,
            ref.record_id,
            ref.tenant_id,
            m.AgentRun.id.label("run_id"),
            m.AgentRun.agent_id,
            *(mark[key].label(key) for key in _MARK_KEYS),
            *columns,
        )
        .select_from(touch)
        .join(
            source,
            and_(source.connection_id == touch.connection_id, source.target == touch.target),
        )
        .join(
            ref,
            and_(
                ref.source_id == source.id,
                ref.entity == touch.entity,
                ref.record_id == touch.record_id,
            ),
        )
        .join(m.AgentRun, m.AgentRun.id == touch.run_id)
        .where(touch.at > func.now() - KEPT_FOR)
    )


async def _changes(
    db: AsyncSession,
    *where: ColumnElement[bool],
    marks: Mapping[uuid.UUID, dict[str, Any] | None] | None = None,
) -> list[Event]:
    """`marks`, by touch: what its run had read when it made the call."""
    marks = marks or {}
    touch = m.WorldTouch
    found = await db.execute(
        _of_touches(touch.id.label("touch_id"), touch.action, touch.at).where(
            touch.action != "read", *where
        )
    )
    return [
        _event(
            row,
            row,
            mark=marks[row.touch_id] if row.touch_id in marks else _mark_in(row),
            what="agent_created" if row.action == "created" else "agent_changed",
            at=row.at,
            origin=f"touch:{row.touch_id}",
        )
        for row in found
    ]


#: What a system says happened so long before a call may still come of it.
CLOCKS_DIFFER: Final = dt.timedelta(minutes=1)
#: More than a run works in one go. `updated_at` of one that is over may be the time that
#: this began: without isolation it is one transaction.
_LONGEST_LEG: Final = dt.timedelta(days=1)


def was_at_work(happened_at: dt.datetime) -> ColumnElement[bool]:
    """Whether what happened then may come of a run (`AgentRun`) that had begun: not if it
    was over for longer than a system is read in. While it waits for somebody's answer it
    does nothing. Those that were over long before fall out unlooked at."""
    from oc8.world.sync import INTERVAL

    run, change = m.AgentRun, m.RunStateTransition
    end = (
        select(func.max(change.at))
        .where(change.tenant_id == run.tenant_id, change.run_id == run.id)
        .scalar_subquery()
    )
    return and_(
        or_(run.state.not_in(_ENDED), run.updated_at >= happened_at - _LONGEST_LEG),
        or_(
            run.state.in_((RunState.QUEUED.value, RunState.RUNNING.value)),
            func.coalesce(end, run.created_at) >= happened_at - INTERVAL,
        ),
    )


async def runs_behind(db: AsyncSession, event_id: uuid.UUID) -> Sequence[m.AgentRun]:
    """The runs that may be why the source told of this: they made the record, or changed
    it, about then, whichever connection they used. The clock of its system may differ, and
    it is read only so often; but what clearly happened before a change does not come of it.
    Of what the source told of after a run began, each change of the run accounts for the
    nearest only."""
    from oc8.world.sync import INTERVAL

    touch, ref, source = m.WorldTouch, m.WorldRef, m.WorldSource
    through, run = aliased(m.WorldSource), aliased(m.AgentRun)
    told, other = m.WorldEvent, aliased(m.WorldEvent)

    def away(happened: Any) -> ColumnElement[dt.timedelta]:
        return func.greatest(happened - touch.at, touch.at - happened)

    is_new = told.what == "created"
    nearer = exists().where(
        other.ref_id == told.ref_id,
        other.origin.startswith("source:"),
        (other.what == "created") == is_new,
        other.stored_at > run.created_at,
        other.happened_at.between(touch.at - CLOCKS_DIFFER, touch.at + INTERVAL),
        away(other.happened_at) < away(told.happened_at),
    )
    runs = (
        select(touch.run_id)
        .join(run, run.id == touch.run_id)
        .join(source, source.tenant_id == touch.tenant_id)
        .join(ref, ref.source_id == source.id)
        .join(told, and_(told.ref_id == ref.id, told.id == event_id))
        .join(
            through,
            and_(
                through.connection_id == touch.connection_id,
                through.system_key == source.system_key,
                through.target == source.target,
            ),
        )
        .where(
            touch.target == source.target,
            touch.entity == ref.entity,
            touch.record_id == ref.record_id,
            touch.action == case((is_new, "created"), else_="changed"),
            touch.at.between(told.happened_at - INTERVAL, told.happened_at + CLOCKS_DIFFER),
            run.created_at < told.stored_at,
            not_(nearer),
        )
    )
    return (await db.scalars(select(m.AgentRun).where(m.AgentRun.id.in_(runs)))).all()


async def own_runs_behind(
    db: AsyncSession, event_id: uuid.UUID, owner_id: uuid.UUID
) -> list[m.AgentRun]:
    """`runs_behind` for the personal agents of a member, whose work is private and no touch:
    by what each run itself keeps of its calls, and as long as it works: a call may have the
    time at which that began. For what tells its owner alone. Not a call whose login was
    changed since, nor one that failed half way: nobody can be sure of it."""
    event = await db.get_one(m.WorldEvent, event_id)
    ref = await db.get_one(m.WorldRef, event.ref_id)
    source = await db.get_one(m.WorldSource, ref.source_id)
    call, run = m.ToolInvocation, m.AgentRun
    last = event.happened_at + CLOCKS_DIFFER
    runs = await db.scalars(
        select(run)
        .join(m.Agent, m.Agent.id == run.agent_id)
        .join(m.Department, m.Department.id == m.Agent.department_id)
        .where(
            m.Department.kind == DEPARTMENT_KIND_PERSONAL,
            m.Department.owner_member_id == owner_id,
            run.created_at < event.stored_at,
            was_at_work(event.happened_at),
            exists().where(call.task_id == run.task_id, call.created_at <= last),
        )
        .options(defer(run.messages))
    )
    found = runs.all()
    if not found:
        return []
    systems = await _systems(db, source.tenant_id)
    conns = {id_: conn for id_, conn in systems.items() if system_key(conn) == source.system_key}
    what = "created" if event.what == "created" else "changed"
    it = (source.target, ref.entity, ref.record_id, what)
    return [
        one
        for one in found
        if any(
            (touch["target"], touch["entity"], touch["record_id"], touch["action"]) == it
            and touch["at"] <= last
            for touch in await _kept_calls(db, one, conns)
        )
    ]


async def with_all_behind(db: AsyncSession, run: m.AgentRun) -> list[m.AgentRun]:
    """The run and those it works for, however its work was handed on: by an agent, a
    decision, a handoff or a flow. Without what a run says, which may be long."""
    of = m.AgentRun
    needed = load_only(of.tenant_id, of.agent_id, of.task_id, of.source, of.context, of.created_at)
    found: dict[uuid.UUID, m.AgentRun] = {}
    left, flows, seen = {run.id}, set[uuid.UUID](), set[uuid.UUID]()
    for _ in range(_HANDED_ON):
        runs = await db.scalars(select(of).where(one_of(of.id, left)).options(needed))
        left = set()
        for one in runs.all():
            found[one.id] = one
            async for before in causal_ancestors(db, one, through_decisions=True):
                left.add(before.id)
            behind = await _handed_by(db, one.id)
            if behind is not None:
                left, flows = left | behind[0], flows | behind[1]
        for flow_id in flows - seen:
            behind = await _behind_flows(db, {flow_id})
            if behind is not None:
                left, flows = left | behind[0], flows | behind[1]
            seen.add(flow_id)
        left -= found.keys()
        if not left and flows <= seen:
            break
    return list(found.values())


async def _tasks(db: AsyncSession, *where: ColumnElement[bool]) -> list[Event]:
    """What became of the tasks whose runs changed a record. Not of those that
    only read it: a schedule that looks at a record every hour does nothing
    to it."""
    ending = m.RunStateTransition
    # Of these runs only: the history of all is long.
    ended = (
        select(func.max(ending.at).label("at"))
        .where(
            ending.tenant_id == m.AgentRun.tenant_id,
            ending.run_id == m.AgentRun.id,
            ending.to_state.in_(_ENDED),
        )
        .correlate(m.AgentRun)
        .lateral()
    )
    found = await db.execute(
        _of_touches(m.Task.id.label("task_id"), m.Task.state, ended.c.at)
        .join(m.Task, m.Task.id == m.AgentRun.task_id)
        .join(ended, ended.c.at.is_not(None))
        .where(m.WorldTouch.action != "read", m.Task.state.in_(_TASK_EVENTS), *where)
        .distinct(m.WorldRef.id, m.Task.id)
        .order_by(m.WorldRef.id, m.Task.id, m.WorldTouch.at.desc())
    )
    return [
        _event(
            row,
            row,
            mark=_mark_in(row),
            what=_TASK_EVENTS[row.state],
            at=row.at,
            origin=_of_record("task", row.task_id, row.entity, row.record_id),
            task_id=str(row.task_id),
        )
        for row in found
    ]


async def _handoffs(db: AsyncSession, *where: ColumnElement[bool]) -> list[Event]:
    """What was handed over after a run of the same task had touched a record."""
    handoff = m.Handoff
    found = await db.execute(
        _of_touches(
            handoff.id.label("handoff_id"),
            handoff.created_at.label("at"),
            handoff.source_task_id.label("task_id"),
        )
        .join(handoff, handoff.source_task_id == m.AgentRun.task_id)
        .where(m.WorldTouch.at <= handoff.created_at, *where)
        .distinct(m.WorldRef.id, handoff.id)
        .order_by(m.WorldRef.id, handoff.id)
    )
    rows = found.all()
    by = {
        (task_id, at): await _handed_over_by(db, task_id, at)
        for task_id, at in {(row.task_id, row.at) for row in rows}
    }
    events: list[Event] = []
    for row in rows:
        if (told := by[(row.task_id, row.at)]) is not None:
            run, mark = told
            origin = _of_record("handoff", row.handoff_id, row.entity, row.record_id)
            handoff_id = str(row.handoff_id)
            events.append(
                _event(
                    row,
                    run,
                    mark=mark,
                    what="handed_over",
                    at=row.at,
                    origin=origin,
                    handoff_id=handoff_id,
                )
            )
    return events


async def _handed_over_by(
    db: AsyncSession, task_id: uuid.UUID, at: dt.datetime
) -> tuple[Any, dict[str, Any] | None] | None:
    """The run that handed the task over, its latest then, and what all its runs
    had read: each may have touched the record. None: it was private work."""
    mark = run_mark()
    found = await db.execute(
        select(
            m.AgentRun.id.label("run_id"),
            m.AgentRun.agent_id,
            *(mark[key].label(key) for key in _MARK_KEYS),
        )
        .where(m.AgentRun.task_id == task_id, m.AgentRun.created_at <= at)
        .order_by(m.AgentRun.created_at)
    )
    runs = found.all()
    if not runs or not await _shared(db, await db.get_one(m.AgentRun, runs[-1].run_id)):
        return None
    read = Mark()
    for run in runs:
        stored = _mark_in(run)
        read |= Mark(entries_of(stored), is_unasked(stored), readers=readers_of(stored))
    return runs[-1], read.kept()


def _of_record(kind: str, what: uuid.UUID, entity: str, record_id: str) -> str:
    return f"{kind}:{what}:{entity}:{record_id}"


def _event(
    ref: Any,
    run: Any,
    *,
    mark: dict[str, Any] | None,
    what: WorkCode,
    at: dt.datetime,
    origin: str,
    **params: Any,
) -> Event:
    return {
        "id": uuid.uuid4(),
        "tenant_id": ref.tenant_id,
        "ref_id": ref.ref_id,
        "what": what,
        "happened_at": at,
        "params": {"agent_id": str(run.agent_id), **params},
        # Codes and names of agents, none of the words the run was told.
        "data_rights": without_private_words(mark),
        "run_id": run.run_id,
        "approval_id": None,
        "member_id": None,
        "origin": f"{ref.source_id}:{origin}",
    }


async def _store(db: AsyncSession, events: Sequence[Event]) -> None:
    """Those that are missing, and the outcome where it was not known yet. Not
    an outcome whose run had read more than the event says: who may see the event
    is not to learn it, nor may the event disappear for them. Of colleagues it may
    have been told more (`_that_hides`). Those whose rows somebody holds are left out."""
    ordered = sorted(events, key=lambda event: str(event["origin"]))
    table = m.WorldEvent.__table__
    add_outcome = (
        update(m.WorldEvent)
        .where(
            table.c.tenant_id == bindparam("of_tenant"),
            table.c.origin == bindparam("of_origin"),
            not_(table.c.params.has_key("outcome")),
            func.coalesce(table.c.data_rights, literal({}, JSONB), type_=JSONB).contains(
                bindparam("had_read", type_=JSONB)
            ),
        )
        .values(params=bindparam("with_outcome", type_=JSONB))
    )
    for start in range(0, len(ordered), _CHUNK):
        chunk = ordered[start : start + _CHUNK]
        # Asked first: a row that a run in progress writes to is not waited for.
        known = await db.execute(
            select(table.c.origin, table.c.params.has_key("outcome")).where(
                table.c.tenant_id == chunk[0]["tenant_id"],
                one_of(table.c.origin, [event["origin"] for event in chunk]),
            )
        )
        settled = dict(known.tuples().all())
        if new := await _free(db, [e for e in chunk if e["origin"] not in settled]):
            await db.execute(
                insert(m.WorldEvent)
                .values(new)
                .on_conflict_do_nothing(index_elements=[table.c.tenant_id, table.c.origin])
            )
        for told in chunk:
            if "outcome" in told["params"] and settled.get(told["origin"]) is False:
                late = {
                    "of_tenant": told["tenant_id"],
                    "of_origin": told["origin"],
                    "had_read": _that_hides(told["data_rights"]),
                    "with_outcome": told["params"],
                }
                await (await db.connection()).execute(add_outcome, late)


def _that_hides(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    """The mark without `COLLEAGUES`: that hides nothing inside, and an outcome is a code
    with none of their words in it."""
    entries = entries_of(stored) - {COLLEAGUES}
    return Mark(entries, is_unasked(stored), readers=readers_of(stored)).kept() or {}


async def _free(db: AsyncSession, events: list[Event]) -> list[Event]:
    """Those whose rows are not held: a new event locks each it refers to, and
    an engine holds its run for the whole leg."""
    for kind, key in (
        (m.WorldRef, "ref_id"),
        (m.AgentRun, "run_id"),
        (m.ApprovalRequest, "approval_id"),
        (m.OrgMember, "member_id"),
    ):
        if ids := {event[key] for event in events} - {None}:
            query = select(kind.id).where(one_of(kind.id, ids)).order_by(kind.id)
            locked = query.with_for_update(read=True, key_share=True, skip_locked=True)
            free = {None, *await db.scalars(locked)}
            events = [event for event in events if event[key] in free]
    return events


# ------------------------------------------------------------ what people said


async def _is_mapped(db: AsyncSession, connection_ids: Collection[uuid.UUID] | None = None) -> bool:
    """Whether one of the connections, or any, is on the map at all."""
    query = select(m.WorldSource.id).limit(1)
    if connection_ids is not None:
        query = query.where(one_of(m.WorldSource.connection_id, connection_ids))
    return await db.scalar(query) is not None


async def _cards_naming(
    db: AsyncSession, refs: Collection[uuid.UUID], creators: Collection[uuid.UUID]
) -> list[m.ApprovalRequest]:
    """Decided cards that may be about one of the records, or were raised by one
    of the runs that created them; `_decisions` looks closer."""
    rows = await db.execute(
        select(m.McpConnection, m.WorldRef.record_id)
        .join(m.WorldSource, m.WorldSource.connection_id == m.McpConnection.id)
        .join(m.WorldRef, m.WorldRef.source_id == m.WorldSource.id)
        .where(one_of(m.WorldRef.id, refs))
    )
    records: dict[m.McpConnection, set[str]] = {}
    for conn, record_id in rows.tuples():
        records.setdefault(conn, set()).add(record_id)
    found: dict[uuid.UUID, m.ApprovalRequest] = {}
    for conn, ids in records.items():
        system = _System.of(conn)
        if system is None:
            continue
        cards = await decided_tool_cards(
            db,
            tenant_id=conn.tenant_id,
            connection_id=conn.id,
            run_ids=creators,
            naming=(system.id_fields, ids),
            tools=system.bulk_names,
            since=dt.datetime.now(dt.UTC) - KEPT_FOR,
        )
        found |= {card.id: card for card in cards}
    return list(found.values())


@dataclass(frozen=True)
class _Held:
    """A card about a held call, read back as that call."""

    card: m.ApprovalRequest
    run: m.AgentRun
    conn: m.McpConnection
    system: _System
    tool: str
    arguments: Mapping[str, Any]


async def _held(db: AsyncSession, cards: Iterable[m.ApprovalRequest]) -> list[_Held]:
    """The cards about a call on a mapped system that is nobody's own. Asked for
    all of them at once: a run can have many."""
    from oc8.runtime.approval_resume import runs_of_decided_approvals

    calls: list[tuple[m.ApprovalRequest, uuid.UUID, Mapping[str, Any]]] = []
    for card in cards:
        payload = card.payload or {}
        arguments = payload.get("edited_arguments") or payload.get("arguments")
        connection_id = uuid_or_none(payload.get("connection_id"))
        if (
            card.action_type == "tool_send"
            and not is_member_owned(card)
            and connection_id is not None
            and isinstance(arguments, Mapping)
        ):
            calls.append((card, connection_id, arguments))
    if not calls:
        return []
    of_calls = one_of(m.McpConnection.id, {connection_id for _, connection_id, _ in calls})
    systems = {
        conn.id: (conn, system)
        for conn in await db.scalars(select(m.McpConnection).where(of_calls))
        if (system := _System.of(conn)) is not None
    }
    calls = [call for call in calls if call[1] in systems]
    raised = await runs_of_decided_approvals(db, [card.id for card, *_ in calls])
    runs = await db.scalars(
        select(m.AgentRun)
        .where(one_of(m.AgentRun.id, set(raised.values())))
        .options(defer(m.AgentRun.messages))
    )
    shared = {run.id: run for run in runs.all() if await _shared(db, run)}
    held: list[_Held] = []
    for card, connection_id, arguments in calls:
        run_id = raised.get(card.id)
        if run_id is not None and run_id in shared:
            conn, system = systems[connection_id]
            tool = system.real(str(card.payload.get("tool") or ""))
            held.append(_Held(card, shared[run_id], conn, system, tool, arguments))
    return held


async def _place_of_held(db: AsyncSession, card: m.ApprovalRequest) -> str | None:
    """Where the held call goes, or would have gone, as things are now."""
    held = next(iter(await _held(db, [card])), None)
    if held is None:
        return None
    return await _place_now(db, held.run, held.conn, held.tool)


async def _place_now(
    db: AsyncSession, run: m.AgentRun, conn: m.McpConnection, tool: str
) -> str | None:
    """Where a call of the run would go now. None: nobody can tell."""
    from oc8.connections.access import ConnectionRequired
    from oc8.connections.runtime_env import login_now

    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return None
    try:
        login = await login_now(db, run=run, agent=agent, conn=conn, tool=tool)
    except (ConnectionRequired, PermissionError):
        return None
    return await _place(db, conn, login_key(conn, login))


@dataclass(frozen=True)
class Waiting:
    """A held call at a record, without anything of what it was called with: that may name
    records whoever sees this one does not see."""

    approval_id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str
    asks: Literal["read", "change"]
    #: By its name in the manifest of the capa, not as the model wrote it.
    tool: str
    system: str
    since: dt.datetime


async def waiting_at(
    db: AsyncSession, refs: Collection[uuid.UUID], *, actor: DecisionActor
) -> tuple[list[Waiting], bool]:
    """The held calls that name one of `refs`, all of them visible to the actor, the one that
    waits longest first, and whether there may be more than the `MOST_WAITING` that are looked
    at. Only what the actor may see today and read, and only where the call goes to the place
    the record is from: elsewhere the same id is another one."""
    from oc8.approvals.content import hidden_cards
    from oc8.runtime.approval_resume import runs_of_approvals

    rows = await db.execute(
        select(m.McpConnection, m.WorldSource.target, m.WorldRef.entity, m.WorldRef.record_id)
        .join(m.WorldSource, m.WorldSource.connection_id == m.McpConnection.id)
        .join(m.WorldRef, m.WorldRef.source_id == m.WorldSource.id)
        .where(one_of(m.WorldRef.id, refs))
    )
    there: dict[m.McpConnection, dict[Record, set[str]]] = {}
    for conn, place, *record in rows.tuples():
        there.setdefault(conn, {}).setdefault((record[0], record[1]), set()).add(place)
    named: list[tuple[m.ApprovalRequest, m.McpConnection, _System, str, set[str]]] = []
    for conn, records in there.items():
        if (system := _System.of(conn)) is None:
            continue
        cards = await pending_tool_cards(
            db,
            actor=actor,
            connection_id=conn.id,
            naming=(system.id_fields, {record_id for _, record_id in records}),
            tools=system.bulk_names,
        )
        for card in cards:
            arguments = card.payload.get("arguments")
            if not isinstance(arguments, Mapping):
                continue
            tool = system.real(str(card.payload.get("tool") or ""))
            of = [records[one] for one in system.named(tool, arguments) if one in records]
            if of:
                named.append((card, conn, system, tool, set().union(*of)))
    hidden = await hidden_cards(db, [card for card, *_ in named], reader=actor)
    named = [one for one in named if one[0].id not in hidden]
    named.sort(key=lambda one: (one[0].created_at, one[0].id))
    first = named[:MOST_WAITING]
    run_ids = await runs_of_approvals(db, [card for card, *_ in first])
    raised = await db.scalars(
        select(m.AgentRun)
        .where(one_of(m.AgentRun.id, set(run_ids.values())))
        .options(defer(m.AgentRun.messages))
    )
    runs = {run.id: run for run in raised}
    names = await db.execute(
        select(m.Agent.id, m.Agent.name).where(one_of(m.Agent.id, {c.agent_id for c, *_ in first}))
    )
    agents = dict(names.tuples().all())
    goes_to: dict[tuple[uuid.UUID, uuid.UUID, str], str | None] = {}
    waiting: list[Waiting] = []
    for card, conn, system, tool, places in first:
        run = runs.get(run_ids[card.id]) if card.id in run_ids else None
        if run is None or card.agent_id is None or card.agent_id not in agents:
            continue
        if (call := (run.id, conn.id, tool)) not in goes_to:
            goes_to[call] = await _place_now(db, run, conn, tool)
        if goes_to[call] in places:
            waiting.append(
                Waiting(
                    approval_id=card.id,
                    agent_id=card.agent_id,
                    agent_name=agents[card.agent_id],
                    asks="read" if system.reads(tool) else "change",
                    tool=tool,
                    system=conn.name,
                    since=card.created_at,
                )
            )
    return waiting, len(named) > MOST_WAITING


async def _decisions(
    db: AsyncSession,
    cards: Iterable[m.ApprovalRequest],
    *,
    only: Collection[uuid.UUID] | None = None,
    marks: Mapping[uuid.UUID, dict[str, Any] | None] | None = None,
) -> list[Event]:
    """Who decided what about which record, why, and what came of a yes. `only`:
    of these records. `marks`: as for `_changes`."""
    marks = marks or {}
    decided = [c for c in cards if c.decided_at is not None and c.decided_by is not None]
    held = await _held(db, decided)
    if not held:
        return []
    run_ids = {one.run.id for one in held}
    touches: dict[uuid.UUID, list[m.WorldTouch]] = {run_id: [] for run_id in run_ids}
    for touch in await db.scalars(
        select(m.WorldTouch).where(one_of(m.WorldTouch.run_id, run_ids)).order_by(m.WorldTouch.at)
    ):
        if touch.run_id is not None:
            touches[touch.run_id].append(touch)
    turns: dict[uuid.UUID, list[dt.datetime]] = {}
    for card in await decided_tool_cards(db, tenant_id=held[0].card.tenant_id, run_ids=run_ids):
        if (run_id := uuid_or_none(card.payload.get("run_id"))) and card.decided_at is not None:
            turns.setdefault(run_id, []).append(card.decided_at)
    mark = run_mark()
    found = await db.execute(
        select(
            m.AgentRun.id.label("run_id"),
            m.AgentRun.agent_id,
            m.AgentRun.state,
            m.AgentRun.context["toolCalls"].label("calls"),
            *(mark[key].label(key) for key in _MARK_KEYS),
        ).where(one_of(m.AgentRun.id, run_ids))
    )
    runs = {row.run_id: row for row in found}
    about = [
        (one, _about(one, touches[one.run.id], turns.get(one.run.id, ()), runs[one.run.id]))
        for one in held
    ]
    refs = await _refs_of(db, about)
    people = set(
        await db.scalars(
            select(m.OrgMember.id).where(one_of(m.OrgMember.id, {c.decided_by for c in decided}))
        )
    )
    events: list[Event] = []
    for one, what in about:
        run = runs[one.run.id]
        for record, came in what.records.items():
            for ref in refs.get((one.conn.id, what.place, *record), ()):
                if only is None or ref.ref_id in only:
                    call = came.touch_id if came is not None else None
                    read = marks[call] if call is not None and call in marks else _mark_in(run)
                    events.append(_decision(one.card, ref, run, came, read, people))
    return events


@dataclass(frozen=True)
class _Came:
    """What came of a yes for a record, and the touch that shows it."""

    outcome: Literal["done", "not_done"]
    touch_id: uuid.UUID | None = None


@dataclass(frozen=True)
class _About:
    """The records a decision was about and what became of each, in one place
    (None: not known)."""

    place: str | None
    records: Mapping[Record, _Came | None]


def _about(
    held: _Held, touches: Sequence[m.WorldTouch], turns: Collection[dt.datetime], run: Any
) -> _About:
    decided_at = held.card.decided_at
    assert decided_at is not None
    of_system = [touch for touch in touches if touch.connection_id == held.conn.id]
    places = {touch.target for touch in of_system}
    place = held.card.payload.get(PLACE_KEY) or (places.pop() if len(places) == 1 else None)
    # The run waited until this decision and does so again at its next card, so
    # what it did between the two is what this one let through.
    until = min((turn for turn in turns if turn > decided_at), default=None)
    after = [
        touch
        for touch in of_system
        if touch.target == place and touch.at >= decided_at and (until is None or touch.at < until)
    ]
    named = held.system.named(held.tool, held.arguments)
    if held.card.status != "approved":
        return _About(place, dict.fromkeys(named))
    if not named:
        # A new record has no id before the call: the first one made then.
        made = [touch for touch in after if touch.action == "created"]
        first = [touch for touch in made if touch.at == made[0].at]
        return _About(place, {(t.entity, t.record_id): _Came("done", t.id) for t in first})
    reads = held.system.reads(held.tool)
    done = {(t.entity, t.record_id): t.id for t in after if (t.action == "read") == reads}
    # A missing touch says nothing, as the note may be what is missing. Nor does
    # a call that failed: it may have timed out, or stopped half way.
    not_done = run.state in _ENDED and _had_no_effect(held, run.calls, decided_at)
    otherwise = _Came("not_done") if not_done else None
    return _About(
        place,
        {rec: _Came("done", done[rec]) if rec in done else otherwise for rec in named},
    )


def _had_no_effect(held: _Held, calls: object, since: dt.datetime) -> bool:
    """Whether the run's record leaves no doubt that the held call was not carried
    out: every time it lists it, it was refused, or failed and provably changed
    nothing. One that timed out may be tried again and refused then."""
    ran = [
        call
        for call in (calls if isinstance(calls, list) else ())
        if isinstance(call, dict)
        and held.system.real(str(call.get("tool") or "")) == held.tool
        and call.get("connection") in (None, held.conn.name)
        and call.get("arguments") == held.arguments
        # Where it was held.
        and call.get("state") != "awaiting_approval"
    ]
    return bool(ran) and all(_was_not_done(call, since) for call in ran)


def _was_not_done(call: Mapping[str, Any], since: dt.datetime) -> bool:
    started = call.get("startedAt")
    try:
        if started is not None and dt.datetime.fromisoformat(str(started)) < since:
            return False
    except (ValueError, TypeError):
        return False
    state = call.get("state")
    return state == "denied" or (state == "failed" and call.get(CHANGED_NOTHING_KEY) is True)


async def _refs_of(
    db: AsyncSession, about: Sequence[tuple[_Held, _About]]
) -> dict[tuple[Any, ...], list[Any]]:
    """The records on the map, by connection, place, kind and id."""
    ref, source = m.WorldRef, m.WorldSource
    places = {what.place for _, what in about if what.place is not None and what.records}
    records = {record for _, what in about for record in what.records}
    found: dict[tuple[Any, ...], list[Any]] = {}
    if not places:
        return found
    rows = await db.execute(
        select(
            ref.id.label("ref_id"),
            ref.source_id,
            ref.entity,
            ref.record_id,
            ref.tenant_id,
            source.connection_id,
            source.target,
        )
        .join(source, source.id == ref.source_id)
        .where(
            one_of(source.connection_id, {held.conn.id for held, _ in about}),
            one_of(source.target, places),
            one_of(ref.entity, {entity for entity, _ in records}),
            one_of(ref.record_id, {record_id for _, record_id in records}),
        )
    )
    for row in rows:
        key = (row.connection_id, row.target, row.entity, row.record_id)
        found.setdefault(key, []).append(row)
    return found


def _decision(
    card: m.ApprovalRequest,
    ref: Any,
    run: Any,
    came: _Came | None,
    mark: dict[str, Any] | None,
    people: Collection[uuid.UUID],
) -> Event:
    assert card.decided_at is not None
    # An agent's words are out of a private conversation, and more people see the record.
    private = PRIVATE_WORDS_KEY in (card.payload or {})
    said = {
        **({"reason": card.reason} if card.reason and not private else {}),
        **({"outcome": came.outcome} if came is not None else {}),
    }
    event = _event(
        ref,
        run,
        mark=mark,
        what="approved" if card.status == "approved" else "rejected",
        at=card.decided_at,
        origin=_of_record("approval", card.id, ref.entity, ref.record_id),
        **said,
    )
    member_id = card.decided_by if card.decided_by in people else None
    return {**event, "approval_id": card.id, "member_id": member_id}


# -------------------------------------------------------- what was done before


async def backfill_touches() -> None:
    """The changes agents made in the last `BACKFILL` before touches were kept,
    once for every organisation, some runs at a time. Only of runs that are over,
    and only calls whose connection and login were stored with their result
    (`ToolInvocation`): reads were not."""
    due = not_(m.Organization.settings.has_key(BACKFILLED_KEY))
    await _for_tenants("earlier work", due, _backfill, _RUNS_A_TICK)


#: By kind of work: the organisation the last tick came to. The next one begins
#: after it, as a large one can use up a tick.
_stopped_at: dict[str, uuid.UUID] = {}


async def _for_tenants(
    what: str,
    due: ColumnElement[bool],
    step: Callable[[uuid.UUID, int, float], Awaitable[int]],
    left: int,
) -> None:
    """One tick: `step` for each organisation in turn, until `left` or the time is
    used up."""
    from oc8.db.session import tenant_session

    async with tenant_session(None) as db:
        tenants = sorted(await db.scalars(select(m.Organization.id).where(due)))
    last = _stopped_at.get(what, uuid.UUID(int=0))
    tenants.sort(key=lambda tenant_id: tenant_id <= last)
    now = time.monotonic()
    until = now + _SECONDS_A_TICK
    tenants = [t for t in tenants if t not in _no_system or now - _no_system[t] >= _LOOK_AGAIN]
    for tenant_id in tenants:
        _stopped_at[what] = tenant_id
        try:
            left = await step(tenant_id, left, until)
        except Exception as exc:
            logger.error(
                "%s of tenant %s was not added to the map: %s", what, tenant_id, type(exc).__name__
            )
        if left <= 0 or time.monotonic() >= until:
            return


#: When an organisation was found to have no mapped system. Nobody can ask for all
#: at once: only the organisations themselves are read across organisations.
_no_system: dict[uuid.UUID, float] = {}


async def _systems(db: AsyncSession, tenant_id: uuid.UUID) -> dict[uuid.UUID, m.McpConnection]:
    found = await db.scalars(select(m.McpConnection))
    conns = {conn.id: conn for conn in found if mapped(conn) is not None}
    if conns:
        _no_system.pop(tenant_id, None)
    else:
        _no_system[tenant_id] = time.monotonic()
    return conns


@dataclass(frozen=True)
class _Sweep:
    """A look at what ended or was decided, up to where it has come."""

    began: dt.datetime
    at: dt.datetime
    last: uuid.UUID


#: By organisation: when the last full look began, and the one that goes on.
_swept: dict[uuid.UUID, dt.datetime] = {}
_sweeps: dict[uuid.UUID, _Sweep] = {}


async def make_up_events() -> None:
    """The events still missing of runs that ended lately, and of late decisions:
    the run and the record's delivery may have been committed in the same moment,
    or a row was held. Making the others again changes nothing."""
    await _for_tenants("a missing event", true(), _make_up, _RUNS_A_TICK)


async def _make_up(tenant_id: uuid.UUID, left: int, until: float) -> int:
    """How many runs and decisions the tick has left."""
    from oc8.db.session import tenant_session

    sweep = _sweeps.get(tenant_id)
    if sweep is None:
        now, full = dt.datetime.now(dt.UTC), _swept.get(tenant_id)
        since = now - _AFTER_RESTART if full is None else min(full - _OVERLAP, now - _AT_LEAST)
        sweep = _Sweep(now, since, uuid.UUID(int=0))
    async with tenant_session(tenant_id) as db:
        if not await _systems(db, tenant_id) or not await _is_mapped(db):
            return left
        work = await _ended_or_decided(db, tenant_id, sweep, left)
        looked_at = len(work)
        notes = [note for *_, note in work]
        if not await _tried("events", db, partial(_tell_all, db, notes)):
            # One by one, as one of them is at fault.
            looked_at = 0
            for note in notes:
                await _tried("an event", db, partial(_tell_all, db, [note]))
                looked_at += 1
                if time.monotonic() >= until:
                    break
    # Only now, as the commit may fail.
    if looked_at == len(work) < left:
        _swept[tenant_id] = sweep.began
        _sweeps.pop(tenant_id, None)
    else:
        at, last, _ = work[looked_at - 1]
        _sweeps[tenant_id] = _Sweep(sweep.began, at, last)
    return left - looked_at


async def _ended_or_decided(
    db: AsyncSession, tenant_id: uuid.UUID, sweep: _Sweep, limit: int
) -> list[tuple[dt.datetime, uuid.UUID, _Ended | _Decided]]:
    """The next ones, in the order of time."""
    ended = m.RunStateTransition
    runs = await db.execute(
        select(ended.at, ended.run_id, m.AgentRun.task_id)
        .join(m.AgentRun, m.AgentRun.id == ended.run_id)
        .where(
            ended.to_state.in_(_ENDED),
            ended.at >= sweep.at,
            tuple_(ended.at, ended.run_id) > (sweep.at, sweep.last),
            m.AgentRun.task_id.is_not(None),
        )
        .order_by(ended.at, ended.run_id)
        .limit(limit)
    )
    cards = await tool_cards_decided_after(
        db, tenant_id=tenant_id, after=(sweep.at, sweep.last), limit=limit
    )
    work: list[tuple[dt.datetime, uuid.UUID, _Ended | _Decided]] = [
        *((run.at, run.run_id, _Ended(tenant_id, run.run_id, run.task_id)) for run in runs),
        *((at, card_id, _Decided(tenant_id, card_id)) for at, card_id in cards),
    ]
    return sorted(work, key=lambda one: one[:2])[:limit]


async def _backfill(tenant_id: uuid.UUID, left: int, until: float) -> int:
    """How many runs the tick has left."""
    from oc8.db.session import tenant_session

    since = dt.datetime.now(dt.UTC) - BACKFILL
    settings = m.Organization.settings
    of_tenant = m.Organization.id == tenant_id
    while True:
        async with tenant_session(tenant_id) as db:
            # One worker at a time: two would each add the same call.
            slot = func.hashtextextended(f"world-backfill:{tenant_id}", 0)
            if not await db.scalar(select(func.pg_try_advisory_xact_lock(slot))):
                return left
            conns = await _systems(db, tenant_id)
            if not conns:
                return left
            stored = await db.scalar(select(settings[_BACKFILL_AFTER_KEY].astext).where(of_tenant))
            after = uuid_or_none(stored)
            at_once = min(_RUNS_AT_ONCE, left)
            runs = await _runs_before(db, since=since, after=after, limit=at_once)
            looked_at = 0
            for run in runs:
                after = run.id
                try:
                    async with contained(db):
                        await _add_earlier(db, run, conns)
                except Exception as exc:
                    logger.error(
                        "earlier work of run %s was not added to the map: %s",
                        after,
                        type(exc).__name__,
                    )
                looked_at += 1
                if time.monotonic() >= until:
                    break
            left -= looked_at
            done = looked_at == len(runs) < at_once
            # In one statement: others write to the settings too.
            if done:
                mark = {BACKFILLED_KEY: dt.datetime.now(dt.UTC).isoformat()}
                merged = settings.op("-")(_BACKFILL_AFTER_KEY).op("||")(literal(mark, JSONB))
            else:
                merged = settings.op("||")(literal({_BACKFILL_AFTER_KEY: str(after)}, JSONB))
            await db.execute(update(m.Organization).where(of_tenant).values(settings=merged))
        if done or left <= 0 or time.monotonic() >= until:
            return left


async def forget_backfill(db: AsyncSession, tenant_id: uuid.UUID) -> None:
    """The touches are gone, as after a restore: `backfill_touches` begins anew. What the
    runs of the last `BACKFILL` have a touch of is not added twice."""
    settings = m.Organization.settings
    without = settings.op("-")(BACKFILLED_KEY).op("-")(_BACKFILL_AFTER_KEY)
    await db.execute(
        update(m.Organization)
        .where(m.Organization.id == tenant_id)
        .values(settings=without)
        .execution_options(synchronize_session=False)
    )


async def _runs_before(
    db: AsyncSession, *, since: dt.datetime, after: uuid.UUID | None, limit: int
) -> list[m.AgentRun]:
    """Finished runs nothing was noted of."""
    noted = select(m.WorldTouch.id).where(m.WorldTouch.run_id == m.AgentRun.id).exists()
    wrote = select(m.ToolInvocation.id).where(m.ToolInvocation.task_id == m.AgentRun.task_id)
    query = (
        select(m.AgentRun)
        .where(m.AgentRun.state.in_(_ENDED), m.AgentRun.created_at >= since, wrote.exists(), ~noted)
        .options(defer(m.AgentRun.messages))
        .order_by(m.AgentRun.id)
        .limit(limit)
    )
    if after is not None:
        query = query.where(m.AgentRun.id > after)
    return list(await db.scalars(query))


async def _add_earlier(
    db: AsyncSession, run: m.AgentRun, conns: Mapping[uuid.UUID, m.McpConnection]
) -> None:
    if not await _shared(db, run):
        return
    touches = await _kept_calls(db, run, conns)
    if not touches:
        return
    await db.execute(insert(m.WorldTouch), touches)
    found = await db.execute(
        _of_touches()
        .with_only_columns(m.WorldRef)
        .where(one_of(m.WorldTouch.id, [touch["id"] for touch in touches]))
        .distinct(m.WorldRef.id)
    )
    await attach_history(db, list(found.scalars()))


async def _kept_calls(
    db: AsyncSession, run: m.AgentRun, conns: Mapping[uuid.UUID, m.McpConnection]
) -> list[dict[str, Any]]:
    """The records the run changed or made, by its own list of calls and what was stored of
    their results, as touches that nobody has written."""
    listed = (run.context or {}).get("toolCalls")
    calls = [c for c in listed if isinstance(c, dict)] if isinstance(listed, list) else []
    stored = await db.scalars(
        select(m.ToolInvocation).where(
            m.ToolInvocation.task_id == run.task_id,
            one_of(m.ToolInvocation.connection_id, list(conns)),
            m.ToolInvocation.account_id.is_not(None),
            # Before it, another run of the task made the call.
            m.ToolInvocation.created_at >= run.created_at,
        )
    )
    touches: list[dict[str, Any]] = []
    for kept in stored:
        assert kept.connection_id is not None and kept.account_id is not None
        conn = conns[kept.connection_id]
        system = _System.of(conn)
        arguments = next(
            (
                call["arguments"]
                for call in calls
                if call.get("tool") == kept.tool
                and call.get("state", "done") == "done"
                and isinstance(call.get("arguments"), dict)
                and kept.args_hash in kept_under(call["arguments"], conn.id)
            ),
            None,
        )
        if system is None or arguments is None:
            continue
        place = await _place(db, conn, kept.account_id, unchanged_since=kept.created_at)
        if place is None:
            continue
        for record in system.touched(system.real(kept.tool), arguments, kept.result):
            touches.append(_touch(run, conn, kept.account_id, place, *record, kept.created_at))
    return touches


__all__ = [
    "attach_history",
    "backfill_touches",
    "forget_backfill",
    "make_up_events",
    "note_decision",
    "note_handoff",
    "note_run_ended",
    "note_touch",
]
