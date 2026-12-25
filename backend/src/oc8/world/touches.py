"""What agents and people did to the records on the map.

A touch says that a run read or changed a record, on the map or not. Events are
made from what is stored (touches, decided approvals, tasks, handoffs), always
by the same functions: at once for a record the map knows, else when its source
delivers it (`attach_history`). Making them again changes nothing.

Of a call only which record it named is kept, never what was sent or answered.
Nothing is kept of work that is one person's own (`_shared`). An event carries
everything its run had read; a run that is gone can tell no more, and its
touches make no events.

Notes are taken aside (`_aside`): a fault costs the note, never the call.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy import ColumnElement, Select, and_, func, literal, not_, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from oc8 import models as m
from oc8.agent.bulk_calls import created_in, record_identities, stands_for
from oc8.agent.rehearsal import is_rehearsal
from oc8.agent.tool_idempotency import kept_under
from oc8.agent.tool_routing import qualified
from oc8.agent.tool_semantics import record_ids
from oc8.approvals.repo import decided_tool_cards, is_member_owned
from oc8.authz.pdp import classifies, required_right
from oc8.capas.manifest import BULK_TOOLS
from oc8.chat.temporary import in_temporary_chat
from oc8.data_rights.decide import login_key
from oc8.data_rights.touched import (
    AREAS_KEY,
    READ_BY_KEY,
    UNASKED_KEY,
    chain_up,
    run_mark,
    stored_mark,
)
from oc8.db.lists import one_of
from oc8.db.savepoints import contained
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_STANDARD
from oc8.runtime.states import TERMINAL
from oc8.world.sources import mapped, place_of

logger = logging.getLogger(__name__)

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

#: Older touches and events are removed (`runtime.housekeeping`), so a delivery
#: must not make them again.
KEPT: Final = dt.timedelta(days=730)
#: How far back the work done before there was a map is looked at.
BACKFILL: Final = dt.timedelta(days=90)
#: In a decided card's payload: the place its call would have gone to. A refused
#: call never went anywhere, so nothing else could say it later.
PLACE_KEY: Final = "world_place"
#: In an organisation's settings: when its earlier work was added.
BACKFILLED_KEY: Final = "world_touches_backfilled_at"

_LOCK_WAIT: Final = "500ms"
_CHUNK: Final = 500
_RUNS_AT_ONCE: Final = 50
_ENDED: Final = tuple(state.value for state in TERMINAL)
_TASK_EVENTS: Final[Mapping[str, WorkCode]] = {
    "done": "task_done",
    "failed": "task_failed",
    "budget_exceeded": "task_failed",
}
_ERROR: Final = "ERROR:"
_MARK_KEYS: Final = (AREAS_KEY, READ_BY_KEY, UNASKED_KEY)


# --------------------------------------------------------------- what is noted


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
        if system is None or not records:
            return
        async with _aside(db):
            if not await _shared(db, run):
                return
            place = await _place(db, conn, login)
            if place is None:
                return
            now = dt.datetime.now(dt.UTC)
            touches = [_touch(run, conn, login, place, *record, now) for record in records]
            await db.execute(insert(m.WorldTouch), touches)
        if any(action != "read" for *_, action in records):
            # On its own: what cannot be told now is told with the next delivery.
            async with _aside(db):
                events = await _changes(db, one_of(m.WorldTouch.id, [t["id"] for t in touches]))
                if await _is_mapped(db, conn.id):
                    events += await _decisions(db, await _cards_of(db, run))
                await _store(db, events)
    except Exception as exc:
        _missed("a touch", exc)


async def note_decision(db: AsyncSession, approval: m.ApprovalRequest) -> None:
    """After a person decided a held call, in that transaction. Never raises."""
    try:
        async with _aside(db):
            place = await _place_of_held(db, approval)
            if place is None:
                return
            approval.payload = {**approval.payload, PLACE_KEY: place}
            await db.flush()
            await _store(db, await _decisions(db, [approval]))
    except Exception as exc:
        _missed("a decision", exc)


async def note_run_ended(db: AsyncSession, run: m.AgentRun) -> None:
    """After a run ended and its task with it: what became of the task, and of
    the calls people approved. Never raises."""
    if run.task_id is None:
        return
    try:
        async with _aside(db):
            if await _is_mapped(db):
                of_task = m.AgentRun.task_id == run.task_id
                events = [*await _changes(db, of_task), *await _tasks(db, of_task)]
                await _store(db, events + await _decisions(db, await _cards_of(db, run)))
    except Exception as exc:
        _missed("the end of a run", exc)


async def note_handoff(db: AsyncSession, handoff: m.Handoff) -> None:
    """After a handoff was made. Never raises."""
    if handoff.source_task_id is None:
        return
    try:
        async with _aside(db):
            await _store(db, await _handoffs(db, m.Handoff.id == handoff.id))
    except Exception as exc:
        _missed("a handoff", exc)


async def attach_history(db: AsyncSession, refs: Collection[m.WorldRef]) -> None:
    """The events of `refs`, as far as they are missing: for every record a
    source delivers, new or not. A run that was not through when the record came
    could not see it, nor could the record's delivery see that run's touches."""
    await db.flush()
    ids = [ref.id for ref in refs]
    for start in range(0, len(ids), _CHUNK):
        chunk = ids[start : start + _CHUNK]
        of_refs = one_of(m.WorldRef.id, chunk)
        events = await _changes(db, of_refs)
        events += await _tasks(db, of_refs)
        events += await _handoffs(db, of_refs)
        cards = await _cards_naming(db, chunk)
        events += await _decisions(db, cards, only=frozenset(chunk))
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
        named = self.named(tool, arguments)
        if result.startswith(_ERROR):
            # One that stopped half way names the records it had changed by then.
            if self.reads(tool) or stands_for(self.config, tool) is None:
                return []
            done = record_ids(result.removeprefix(_ERROR), self.focus)
            return [(entity, ref, "changed") for entity, ref in named if ref in done]
        if named:
            action: Action = "read" if self.reads(tool) else "changed"
            return [(entity, ref, action) for entity, ref in named]
        if self.reads(tool) or not classifies(tool, self.scopes):
            return []
        created = created_in(tool, arguments, self.focus, self.config, result=result)
        return [(entity, ref, "created") for entity, ref in created]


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
    """Whether the run's work is the organisation's: no test run, and neither its
    agent nor one it works for is a member's own or the assistant, whose chats
    are private. What those hand on they do in that chat, too."""
    if is_rehearsal(run):
        return False
    chain = chain_up(m.AgentRun.id == run.id)
    working = select(m.AgentRun.agent_id).join(chain, chain.c.at == m.AgentRun.id)
    chat = uuid_or_none((run.context or {}).get("chat_session_id"))
    asked = select(m.ChatSession.agent_id).where(m.ChatSession.id == chat)
    private = (
        select(m.Agent.id)
        .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
        .where(
            or_(m.Agent.id.in_(working), m.Agent.id.in_(asked)),
            or_(
                m.Agent.is_tenant_assistant,
                m.Department.kind.is_distinct_from(DEPARTMENT_KIND_STANDARD),
            ),
        )
    )
    if await db.scalar(private.limit(1)) is not None:
        return False
    return not await in_temporary_chat(db, run.context)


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
        .where(touch.at > func.now() - KEPT)
    )


async def _changes(db: AsyncSession, *where: ColumnElement[bool]) -> list[Event]:
    touch = m.WorldTouch
    found = await db.execute(
        _of_touches(touch.id.label("touch_id"), touch.action, touch.at).where(
            touch.action != "read", *where
        )
    )
    return [
        _event(
            row,
            what="agent_created" if row.action == "created" else "agent_changed",
            at=row.at,
            origin=f"touch:{row.touch_id}",
        )
        for row in found
    ]


async def _tasks(db: AsyncSession, *where: ColumnElement[bool]) -> list[Event]:
    """What became of the tasks whose runs changed a record. Not of those that
    only read it: a schedule that looks at a record every hour does nothing
    to it."""
    ended = (
        select(m.RunStateTransition.run_id, func.max(m.RunStateTransition.at).label("at"))
        .where(m.RunStateTransition.to_state.in_(_ENDED))
        .group_by(m.RunStateTransition.run_id)
        .subquery()
    )
    found = await db.execute(
        _of_touches(m.Task.id.label("task_id"), m.Task.state, ended.c.at)
        .join(m.Task, m.Task.id == m.AgentRun.task_id)
        .join(ended, ended.c.run_id == m.AgentRun.id)
        .where(m.WorldTouch.action != "read", m.Task.state.in_(_TASK_EVENTS), *where)
        .distinct(m.WorldRef.id, m.Task.id)
        .order_by(m.WorldRef.id, m.Task.id, m.WorldTouch.at.desc())
    )
    return [
        _event(
            row,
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
        _of_touches(handoff.id.label("handoff_id"), handoff.created_at.label("at"))
        .join(handoff, handoff.source_task_id == m.AgentRun.task_id)
        .where(m.WorldTouch.at <= handoff.created_at, *where)
        .distinct(m.WorldRef.id, handoff.id)
        .order_by(m.WorldRef.id, handoff.id, m.WorldTouch.at.desc())
    )
    return [
        _event(
            row,
            what="handed_over",
            at=row.at,
            origin=_of_record("handoff", row.handoff_id, row.entity, row.record_id),
            handoff_id=str(row.handoff_id),
        )
        for row in found
    ]


def _of_record(kind: str, what: uuid.UUID, entity: str, record_id: str) -> str:
    return f"{kind}:{what}:{entity}:{record_id}"


def _event(row: Any, *, what: WorkCode, at: dt.datetime, origin: str, **params: Any) -> Event:
    """`row`: of the record and the run."""
    return {
        "id": uuid.uuid4(),
        "tenant_id": row.tenant_id,
        "ref_id": row.ref_id,
        "what": what,
        "happened_at": at,
        "params": {"agent_id": str(row.agent_id), **params},
        "data_rights": stored_mark({key: getattr(row, key) for key in _MARK_KEYS}),
        "run_id": row.run_id,
        "approval_id": None,
        "member_id": None,
        "origin": f"{row.source_id}:{origin}",
    }


async def _store(db: AsyncSession, events: Sequence[Event]) -> None:
    """Those that are missing, and the outcome where it was not known yet."""
    ordered = sorted(events, key=lambda event: str(event["origin"]))
    table = m.WorldEvent
    for start in range(0, len(ordered), _CHUNK):
        chunk = ordered[start : start + _CHUNK]
        # Asked first: a row that a run in progress writes to is not waited for.
        known = await db.execute(
            select(table.origin, table.params.has_key("outcome")).where(
                table.tenant_id == chunk[0]["tenant_id"],
                one_of(table.origin, [event["origin"] for event in chunk]),
            )
        )
        settled = dict(known.tuples().all())
        due = [
            event
            for event in chunk
            if not settled.get(event["origin"], "outcome" not in event["params"])
            or event["origin"] not in settled
        ]
        if due:
            new = insert(table).values(due)
            await db.execute(
                new.on_conflict_do_update(
                    index_elements=[table.tenant_id, table.origin],
                    set_={"params": new.excluded.params},
                    where=and_(
                        new.excluded.params.has_key("outcome"),
                        not_(table.params.has_key("outcome")),
                    ),
                )
            )


# ------------------------------------------------------------ what people said


async def _is_mapped(db: AsyncSession, connection_id: uuid.UUID | None = None) -> bool:
    """Whether the connection, or any, is on the map at all."""
    query = select(m.WorldSource.id).limit(1)
    if connection_id is not None:
        query = query.where(m.WorldSource.connection_id == connection_id)
    return await db.scalar(query) is not None


async def _cards_of(db: AsyncSession, run: m.AgentRun) -> list[m.ApprovalRequest]:
    if run.task_id is None:
        return []
    return await decided_tool_cards(
        db, tenant_id=run.tenant_id, task_id=run.task_id, run_ids=[run.id]
    )


async def _cards_naming(db: AsyncSession, refs: Collection[uuid.UUID]) -> list[m.ApprovalRequest]:
    """Decided cards that may be about one of the records; `_decisions` looks
    closer."""
    rows = await db.execute(
        select(m.McpConnection, m.WorldRef.record_id)
        .join(m.WorldSource, m.WorldSource.connection_id == m.McpConnection.id)
        .join(m.WorldRef, m.WorldRef.source_id == m.WorldSource.id)
        .where(one_of(m.WorldRef.id, refs))
    )
    records: dict[m.McpConnection, set[str]] = {}
    for conn, record_id in rows.tuples():
        records.setdefault(conn, set()).add(record_id)
    creators = await db.scalars(
        _of_touches()
        .with_only_columns(m.AgentRun.id)
        .where(m.WorldTouch.action == "created", one_of(m.WorldRef.id, refs))
        .distinct()
    )
    runs = list(creators)
    found: dict[uuid.UUID, m.ApprovalRequest] = {}
    for conn, ids in records.items():
        system = _System.of(conn)
        if system is None:
            continue
        cards = await decided_tool_cards(
            db,
            tenant_id=conn.tenant_id,
            connection_id=conn.id,
            run_ids=runs,
            naming=(system.id_fields, ids),
            tools=system.bulk_names,
            since=dt.datetime.now(dt.UTC) - KEPT,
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

    @classmethod
    async def of(cls, db: AsyncSession, card: m.ApprovalRequest) -> _Held | None:
        """None: about no call on a mapped system, or somebody's own."""
        from oc8.runtime.approval_resume import run_of_approval

        payload = card.payload or {}
        arguments = payload.get("edited_arguments") or payload.get("arguments")
        connection_id = uuid_or_none(payload.get("connection_id"))
        if (
            card.action_type != "tool_send"
            or is_member_owned(card)
            or connection_id is None
            or not isinstance(arguments, Mapping)
        ):
            return None
        conn = await db.get(m.McpConnection, connection_id)
        run = await run_of_approval(db, card)
        system = _System.of(conn) if conn is not None else None
        if conn is None or run is None or system is None or not await _shared(db, run):
            return None
        tool = system.real(str(payload.get("tool") or ""))
        return cls(card, run, conn, system, tool, arguments)


async def _place_of_held(db: AsyncSession, card: m.ApprovalRequest) -> str | None:
    """Where the held call goes, or would have gone, as things are now."""
    from oc8.connections.access import ConnectionRequired
    from oc8.connections.runtime_env import login_now

    held = await _Held.of(db, card)
    agent = await db.get(m.Agent, held.run.agent_id) if held is not None else None
    if held is None or agent is None:
        return None
    try:
        login = await login_now(db, run=held.run, agent=agent, conn=held.conn, tool=held.tool)
    except ConnectionRequired:
        return None
    return await _place(db, held.conn, login_key(held.conn, login))


async def _decisions(
    db: AsyncSession,
    cards: Iterable[m.ApprovalRequest],
    *,
    only: Collection[uuid.UUID] | None = None,
) -> list[Event]:
    """Who decided what about which record, why, and what came of a yes. `only`:
    of these records."""
    decided = [c for c in cards if c.decided_at is not None and c.decided_by is not None]
    held = [found for card in decided if (found := await _Held.of(db, card)) is not None]
    if not held:
        return []
    runs = {one.run.id for one in held}
    touches: dict[uuid.UUID, list[m.WorldTouch]] = {run_id: [] for run_id in runs}
    for touch in await db.scalars(
        select(m.WorldTouch).where(one_of(m.WorldTouch.run_id, runs)).order_by(m.WorldTouch.at)
    ):
        if touch.run_id is not None:
            touches[touch.run_id].append(touch)
    turns: dict[uuid.UUID, list[dt.datetime]] = {}
    for card in await decided_tool_cards(db, tenant_id=held[0].card.tenant_id, run_ids=runs):
        if (run_id := uuid_or_none(card.payload.get("run_id"))) and card.decided_at is not None:
            turns.setdefault(run_id, []).append(card.decided_at)
    people = set(
        await db.scalars(
            select(m.OrgMember.id).where(one_of(m.OrgMember.id, {c.decided_by for c in decided}))
        )
    )
    events: list[Event] = []
    for one in held:
        about = _about(one, touches[one.run.id], turns.get(one.run.id, ()))
        for row in await _refs_of(db, one, about):
            if only is None or row.ref_id in only:
                outcome = about.records[(row.entity, row.record_id)]
                events.append(_decision(one, row, outcome, people))
    return events


@dataclass(frozen=True)
class _About:
    """The records a decision was about and what became of each, in one place
    (None: not known)."""

    place: str | None
    records: Mapping[Record, str | None]


def _about(held: _Held, touches: Sequence[m.WorldTouch], turns: Collection[dt.datetime]) -> _About:
    decided_at = held.card.decided_at
    assert decided_at is not None
    there = [touch for touch in touches if touch.connection_id == held.conn.id]
    places = {touch.target for touch in there}
    place = held.card.payload.get(PLACE_KEY) or (places.pop() if len(places) == 1 else None)
    # The run waited until this decision and does so again at its next card, so
    # what it did between the two is what this one let through.
    until = min((turn for turn in turns if turn > decided_at), default=None)
    after = [t for t in there if t.at >= decided_at and (until is None or t.at < until)]
    named = held.system.named(held.tool, held.arguments)
    if held.card.status != "approved":
        return _About(place, dict.fromkeys(named))
    if not named:
        # A new record has no id before the call: the first one made then.
        made = [touch for touch in after if touch.action == "created"]
        first = [t for t in made if t.at == made[0].at and t.target == place]
        return _About(place, {(t.entity, t.record_id): "done" for t in first})
    reads = held.system.reads(held.tool)
    done = {(t.entity, t.record_id) for t in after if (t.action == "read") == reads}
    # Only of a decision noted when it was made: of an earlier one nobody knows
    # whether its call was noted.
    over = held.run.state in _ENDED and PLACE_KEY in held.card.payload
    return _About(
        place,
        {record: "done" if record in done else "not_done" if over else None for record in named},
    )


async def _refs_of(db: AsyncSession, held: _Held, about: _About) -> list[Any]:
    if about.place is None or not about.records:
        return []
    ref, source, mark = m.WorldRef, m.WorldSource, run_mark()
    found = await db.execute(
        select(
            ref.id.label("ref_id"),
            ref.source_id,
            ref.entity,
            ref.record_id,
            ref.tenant_id,
            m.AgentRun.id.label("run_id"),
            m.AgentRun.agent_id,
            *(mark[key].label(key) for key in _MARK_KEYS),
        )
        .join(source, source.id == ref.source_id)
        .join(m.AgentRun, m.AgentRun.id == held.run.id)
        .where(
            source.connection_id == held.conn.id,
            source.target == about.place,
            tuple_(ref.entity, ref.record_id).in_(list(about.records)),
        )
    )
    return list(found)


def _decision(held: _Held, row: Any, outcome: str | None, people: Collection[uuid.UUID]) -> Event:
    card = held.card
    assert card.decided_at is not None
    said = {
        **({"reason": card.reason} if card.reason else {}),
        **({"outcome": outcome} if outcome is not None else {}),
    }
    event = _event(
        row,
        what="approved" if card.status == "approved" else "rejected",
        at=card.decided_at,
        origin=_of_record("approval", card.id, row.entity, row.record_id),
        **said,
    )
    member_id = card.decided_by if card.decided_by in people else None
    return {**event, "approval_id": card.id, "member_id": member_id}


# -------------------------------------------------------- what was done before


async def backfill_touches() -> None:
    """The changes agents made in the last `BACKFILL` before touches were kept,
    once for every organisation. Only of runs that are over, and only calls whose
    connection and login were stored with their result (`ToolInvocation`): reads
    were not."""
    from oc8.db.session import tenant_session

    async with tenant_session(None) as db:
        due = select(m.Organization.id).where(not_(m.Organization.settings.has_key(BACKFILLED_KEY)))
        tenants = list(await db.scalars(due))
    for tenant_id in tenants:
        try:
            await _backfill(tenant_id)
        except Exception as exc:
            logger.error(
                "earlier work of tenant %s was not added to the map: %s",
                tenant_id,
                type(exc).__name__,
            )


async def _backfill(tenant_id: uuid.UUID) -> None:
    from oc8.db.session import tenant_session

    since = dt.datetime.now(dt.UTC) - BACKFILL
    after: uuid.UUID | None = None
    while True:
        async with tenant_session(tenant_id) as db:
            # One worker at a time: two would each add the same call.
            slot = func.hashtextextended(f"world-backfill:{tenant_id}", 0)
            if not await db.scalar(select(func.pg_try_advisory_xact_lock(slot))):
                return
            conns = {
                conn.id: conn
                for conn in await db.scalars(select(m.McpConnection))
                if mapped(conn) is not None
            }
            runs = await _runs_before(db, since=since, after=after) if conns else []
            for run in runs:
                await _add_earlier(db, run, conns)
            if len(runs) < _RUNS_AT_ONCE:
                # In one statement: others write to the settings too.
                mark = {BACKFILLED_KEY: dt.datetime.now(dt.UTC).isoformat()}
                merged = m.Organization.settings.op("||")(literal(mark, JSONB))
                await db.execute(
                    update(m.Organization)
                    .where(m.Organization.id == tenant_id)
                    .values(settings=merged)
                )
                return
            after = runs[-1].id


async def _runs_before(
    db: AsyncSession, *, since: dt.datetime, after: uuid.UUID | None
) -> list[m.AgentRun]:
    """Finished runs nothing was noted of."""
    noted = select(m.WorldTouch.id).where(m.WorldTouch.run_id == m.AgentRun.id).exists()
    wrote = select(m.ToolInvocation.id).where(m.ToolInvocation.task_id == m.AgentRun.task_id)
    query = (
        select(m.AgentRun)
        .where(m.AgentRun.state.in_(_ENDED), m.AgentRun.created_at >= since, wrote.exists(), ~noted)
        .options(defer(m.AgentRun.messages))
        .order_by(m.AgentRun.id)
        .limit(_RUNS_AT_ONCE)
    )
    if after is not None:
        query = query.where(m.AgentRun.id > after)
    return list(await db.scalars(query))


async def _add_earlier(
    db: AsyncSession, run: m.AgentRun, conns: Mapping[uuid.UUID, m.McpConnection]
) -> None:
    if not await _shared(db, run):
        return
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


__all__ = [
    "attach_history",
    "backfill_touches",
    "note_decision",
    "note_handoff",
    "note_run_ended",
    "note_touch",
]
