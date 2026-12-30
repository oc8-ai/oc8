"""The way to the data: which systems there are, where a record is and how to reach
it, and the few checked queries a capa declares about a kind of record.

A query is a live call of the asker's. It is offered and run only where that very call
would go through without anybody being asked, and with the login the call would have,
their own first. Its text is the capa's, only the ids are filled in, and nothing of the
answer is stored: the audit has that it was asked, by whom and with which login.

What is hidden, what is not there and what may not be asked get one answer (`Nothing`).
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, cast

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    Uuid,
    any_,
    exists,
    func,
    literal,
    not_,
    or_,
    select,
    tuple_,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.mcp_pool import never_reached_the_tool
from oc8.audit import append_event
from oc8.data_rights.touched import entries_of, holds_only, system_key
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.world.contract import WITHIN_A_THING
from oc8.world.fetch import DeclaredCall, answer_to, prepared, query_arguments
from oc8.world.looks import NO_LOOK, Column, Fact, looked
from oc8.world.problems import Problem, WorldProblem
from oc8.world.read import Marks, visible_refs
from oc8.world.read import everything as _everything
from oc8.world.sight import (
    MOST_ASKED,
    SeenRef,
    WorldSight,
    as_told,
    askable,
    confirmed,
    known,
    parts_shown,
    visible,
    world_sight,
)
from oc8.world.sources import Login, leads_to, mapped, organisation_login, place_of
from oc8.world.things import judged
from oc8.world.translate import as_id

if TYPE_CHECKING:
    from oc8.agent.harness.stages.b_direct_access import DirectAccessView
    from oc8.agent.harness.stages.b_usage_limit import UsageHold
    from oc8.authz.pdp import ToolPolicy, UsageLimit
    from oc8.capas.manifest import ToolPackConnection
    from oc8.connections.integrations import Integration
    from oc8.data_rights.asker import Asker
    from oc8.guardrails.runtime import GuardrailContext
    from oc8.world.contract import QueryDecl, WorldDecl

#: Set while a run asks the map something that was not counted as a query
#: (`world.asking.ask_map`).
UNCOUNTED: ContextVar[bool] = ContextVar("world_uncounted", default=False)

#: The most records one query is asked about.
MOST_IDS: Final = MOST_ASKED
#: Of a `glance`: how many records it names, how many that name the thing are counted,
#: and of how many of these it looks at the events.
_MOST_NAMED: Final = 3
_MOST_NAMING: Final = 10_000
_MOST_NEWEST: Final = 20


@dataclass(frozen=True)
class SystemEntry:
    """A connected system the asker can read live, and what it can hold of that: the
    areas released to them, or where their own login decides (`by_own_login`) all there
    are. That login may open less."""

    system: str
    #: Empty where the capa declares no more of its data than the areas.
    holds_kinds: list[str]
    holds_areas: list[str]
    #: The kinds the map has of it. Of a system that is not switched on, or on for
    #: others only, none.
    on_map: list[str]
    #: Said of every system they have a login of their own to, whatever it opens.
    by_own_login: bool


@dataclass(frozen=True)
class SystemMap:
    systems: list[SystemEntry]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Pointer:
    """Where a record is. `tool` and `arguments` read it live, for whoever may; None
    and empty where the capa names no such tool."""

    system: str
    entity: str
    record_id: str
    tool: str | None
    arguments: dict[str, Any]
    url: str | None
    #: As `SeenRef` has it.
    mark: str
    #: Which records of the system the id means (`sources.place_of`).
    place: str


@dataclass(frozen=True)
class Query:
    key: str
    label: str
    label_translations: Mapping[str, str]
    #: What it finds.
    kind: str


@dataclass(frozen=True)
class Offered:
    queries: list[Query]
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Row:
    """A record a query found, and the link to it."""

    record: str
    url: str | None
    #: One for each column, in their order; an empty one has the value None.
    cells: list[Fact]


@dataclass(frozen=True)
class QueryResult:
    system: str
    kind: str
    #: Each with its `id` and the fields the query names.
    records: list[dict[str, Any]]
    #: There are more than these.
    more: bool
    #: The record has more addresses and people, all of which the asker may see, than
    #: were asked about.
    capped: bool
    #: Why there is no answer: then `records` says nothing.
    problem: Problem | None
    silent: list[str]
    by_own_login: bool
    made_from: Marks
    #: What the records are to their system, and the mark of what it said of them.
    entity: str
    mark: str
    #: As of a `Pointer`.
    place: str
    #: `records` as they are shown, in their order.
    columns: list[Column] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)


@dataclass(frozen=True)
class Nothing:
    """No such record or query for this asker: which of them it is, is not said. Of a
    system that is `silent` there may be one."""

    silent: list[str]
    made_from: Marks


def _nothing(sight: WorldSight) -> Nothing:
    return Nothing(sorted(sight.silent), _everything(sight))


# ------------------------------------------------------------------ the system map


async def system_map(
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent | None,
    run: m.AgentRun | None,
    own_login: bool,
) -> SystemMap:
    """The systems the asker can read live without anybody being asked, whether the map
    has them or not, by what the connected capas declare. Asks no system. `agent` and
    `own_login`: as `world_sight`; `run`: the agent's, if there is one."""
    from oc8.connections.integrations import integration_enabled, integration_of_row
    from oc8.data_rights.areas import is_data_system

    sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
    systems: list[SystemEntry] = []
    by_own = sight.by_own_login
    for caller in await _callers(db, sight, asker, agent, run, own_login):
        conn, integration = caller.conn, integration_of_row(caller.conn)
        if (
            integration is None
            or not is_data_system(conn)
            or not await integration_enabled(db, integration)
        ):
            continue
        login = await _login(db, sight, asker, own_login, caller, integration, None)
        if login is None:
            continue
        own = login.owner_member_id is not None
        place = system_key(conn), place_of(conn, login)
        sources = [source_id for source_id, of in sight.places.items() if of == place]
        there = {entity for source_id in sources for entity in _reached(sight, source_id)}
        kinds: set[str] = set()
        areas: set[str] = set()
        on_map: set[str] = set()
        seen: dict[str, bool] = {}
        for read in _reads(conn):
            if not _decided(caller, read.tool, read.arguments):
                continue
            if read.area not in seen:
                seen[read.area] = own or await _is_open(db, asker, caller, read)
            if seen[read.area]:
                areas.add(read.area)
                kinds |= read.kinds
                on_map |= read.kinds if read.entity in there else frozenset()
        if areas:
            systems.append(
                SystemEntry(conn.name, sorted(kinds), sorted(areas), sorted(on_map), own)
            )
            by_own = by_own or own
    systems.sort(key=lambda entry: entry.system)
    # Not with the areas in it: of those nothing was read.
    return SystemMap(systems, by_own, _everything(sight))


@dataclass(frozen=True)
class _Read:
    """A call that reads one area of a system."""

    tool: str
    arguments: dict[str, Any]
    area: str
    entity: str = ""
    kinds: frozenset[str] = frozenset()


def _reads(conn: m.McpConnection) -> Iterator[_Read]:
    """The reads that stand for all of a system: for each kind of record the map knows
    of it the list, else every tool that reads, for each area."""
    from oc8.agent.mcp_auth import mcp_auth
    from oc8.agent.tool_semantics import call_entity
    from oc8.capas.discovery import resolve_tool_pack_connection

    if (found := mapped(conn)) is not None:
        declared, world = found
        for entity, decl in world.entities.items():
            arguments = world.page.arguments(
                entity,
                fields=["id", *decl.fields],
                where=decl.leave_out,
                order="id",
                limit=world.page.size,
            )
            area = declared.data_areas[entity]
            yield _Read(world.list_tool, arguments, area, entity, frozenset(decl.kinds))
        return
    config = conn.config or {}
    pack = resolve_tool_pack_connection(
        str(config.get("_plugin_name", "")), str(config.get("_connection_key", ""))
    )
    # These return no records.
    nothing = pack.metadata_tools if pack is not None else ()
    tools = [t for t in (mcp_auth(conn).tool_scopes or {}).get("read") or () if t not in nothing]
    if pack is None or not pack.data_areas:
        yield from (_Read(tool, {}, "all") for tool in tools)
        return
    spec = pack.config.get("focus_spec") or {}
    for entity, area in pack.data_areas.items():
        arguments = {str(spec["entity_field"]): entity} if spec.get("entity_field") else {}
        for tool in tools:
            if call_entity(tool, arguments, spec) == entity:
                yield _Read(tool, arguments, area, entity)


async def _is_open(db: AsyncSession, asker: Asker, caller: _Caller, read: _Read) -> bool:
    """Whether the data rights let the asker see the area on the organisation's login."""
    from oc8.data_rights.decide import decide_data
    from oc8.data_rights.releases import live_member, release_for, team_departments

    conn, areas = caller.conn, frozenset({read.area})
    if caller.agent is not None:
        verdict = await decide_data(
            db,
            asker=asker,
            agent=caller.agent,
            conn=conn,
            tool=read.tool,
            arguments=read.arguments,
            own_account=False,
            areas=areas,
        )
        return verdict.allowed
    member = await live_member(db, caller.member_id) if caller.member_id else None
    if member is None:
        return False
    theirs = await team_departments(db, member)
    found = await release_for(db, conn=conn, departments=theirs, outside=False, areas=areas)
    return found is not None


def _reached(sight: WorldSight, source_id: uuid.UUID) -> frozenset[str]:
    """The kinds that are released, or that the asker's own login may open: once the
    systems were asked, only those it does."""
    own = sight.own.get(source_id)
    theirs = {
        kind for kind in (own.kinds if own else ()) if (source_id, kind) not in sight.asking.closed
    }
    return sight.kinds.get(source_id, frozenset()) | theirs


def declared_kinds() -> frozenset[str]:
    """The kinds the capas on this installation declare. It reads their files."""
    from oc8.capas.discovery import discover_plugins, resolve_tool_pack_connection

    kinds: set[str] = set()
    for capa in discover_plugins():
        pack = (capa.manifest or {}).get("tool_pack") or {}
        for one in pack.get("connections", ()):
            if "world" not in one:
                continue
            declared = resolve_tool_pack_connection(capa.plugin_id, one.get("key", "default"))
            if declared is None or declared.world is None:
                continue
            for entity in declared.world.entities.values():
                kinds.add(entity.kind)
                kinds.update(kind for of in entity.kind_when.values() for kind in of.values())
                if entity.part_of is not None:
                    kinds.add(entity.part_of.kind)
    return frozenset(kinds)


async def has_systems(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Whether the organisation has a system on the map at all."""
    of_it = exists().where(m.WorldSource.tenant_id == tenant_id)
    return bool(await db.scalar(select(of_it)))


# ------------------------------------------------------------------- a short look


@dataclass(frozen=True)
class Glance:
    """The little there is to say of a thing in passing."""

    ref_id: uuid.UUID
    #: What it names, by kind and name.
    belongs_to: list[tuple[str, str]]
    #: By kind, how many open records name it, and whether there may be more.
    open: dict[str, int]
    more_open: bool
    #: The newest event of it, or of the newest records that name it.
    last: Last | None
    made_from: Marks


@dataclass(frozen=True)
class Last:
    kind: str
    name: str
    what: str
    at: dt.datetime
    by_agent: bool
    field: str | None
    new: Any


async def on_the_map(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    system: str,
    record: tuple[str, str],
    entries: Collection[str],
) -> bool:
    """Whether there is such a record (its kind there and its id) under one of these
    entries, whatever place the system is at. For whoever may know that: it asks nobody's
    rights."""
    ref, source = m.WorldRef, m.WorldSource
    found = await db.scalar(
        select(ref.id)
        .join(source, source.id == ref.source_id)
        .where(source.tenant_id == tenant_id, source.system_key == system)
        .where(tuple_(ref.entity, ref.record_id) == record, one_of(ref.entry, entries))
        .limit(1)
    )
    return found is not None


async def glance(
    db: AsyncSession, sight: WorldSight, record: tuple[str, str, str, str]
) -> Glance | None:
    """Of a record as a call names it (its system and place, kind and id), whichever
    connection read it. From releases alone (`sight` without own logins), and in a few
    statements, whatever there is: `read.view` takes three times as long for a big
    customer. None: it is not there, or hidden."""
    if sight.own:
        raise ValueError("a glance asks no system")
    ref, source, link = m.WorldRef, m.WorldSource, m.WorldLink
    of_it = tuple_(source.system_key, source.target, ref.entity, ref.record_id)
    joined = select(ref).join(source, source.id == ref.source_id)
    found = await db.scalars(
        joined.where(of_it == record, visible(sight)).order_by(ref.id).limit(1)
    )
    here = next((seen for one in found if (seen := as_told(sight, one)) is not None), None)
    if here is None:
        return None
    records = (await judged(db, sight, [here])).thing(here.id)
    ids = {here.id, *(one.id for one in records)}
    rows = await db.scalars(
        select(ref)
        .where(
            _any_of(ref.id, select(link.to_ref_id).where(one_of(link.from_ref_id, ids))),
            not_(one_of(ref.id, ids)),
            visible(sight),
        )
        .order_by(ref.name, ref.id)
        .limit(_MOST_NAMED)
    )
    named = [seen for one in rows if (seen := as_told(sight, one)) is not None]
    count, more, newest = await _naming(db, sight, ids)
    last, read = await _last(db, sight, ids | newest)
    return Glance(
        here.id,
        belongs_to=[(one.kind, one.name) for one in named],
        open={kind: sum(of.values()) for kind, of in sorted(count.items())},
        more_open=more,
        last=last,
        made_from=frozenset(one.mark for one in (here, *records, *named))
        | {entry for of in count.values() for entry in of}
        | read,
    )


def _any_of(id_: Any, ids: Select[Any]) -> ColumnElement[bool]:
    """`id_ IN (ids)`, always by the index: while the database has no statistics, as
    right after a fill, it reads all records for the other."""
    return cast(ColumnElement[bool], id_ == any_(func.array(ids.scalar_subquery())))


async def _naming(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> tuple[dict[str, dict[str, int]], bool, set[uuid.UUID]]:
    """Of the visible records that name these: how many are open, by kind and area, each
    once whichever connection read it; whether not all were counted, which is said of
    visible ones only; and those that changed last."""
    ref, source, link = m.WorldRef, m.WorldSource, m.WorldLink
    names_it = _any_of(ref.id, select(link.from_ref_id).where(one_of(link.to_ref_id, ids)))
    some = (
        select(
            *(ref.id, ref.kind, ref.entry, ref.is_open, ref.changed_there),
            *(source.system_key, source.target, ref.entity, ref.record_id),
        )
        .join(source, source.id == ref.source_id)
        .where(names_it, not_(one_of(ref.id, ids)), visible(sight))
        .limit(_MOST_NAMING + 1)
        .cte("naming")
    )
    one = some.c
    record = tuple_(one.system_key, one.target, one.entity, one.record_id)
    nobody, no_text = literal(None, Uuid), literal(None, Text)
    opened = (
        select(one.kind, one.entry, func.count(record.distinct()), nobody)
        .where(one.is_open)
        .group_by(one.kind, one.entry)
    )
    newest = (
        select(no_text, no_text, literal(0), one.id)
        .order_by(one.changed_there.desc(), one.id)
        .limit(_MOST_NEWEST)
        .subquery()
    )
    every = select(no_text, no_text, func.count(), nobody).select_from(some)
    count: dict[str, dict[str, int]] = {}
    last: set[uuid.UUID] = set()
    more = False
    for kind, entry, many, id_ in await db.execute(union_all(opened, select(newest), every)):
        if kind is not None:
            count.setdefault(kind, {})[entry] = many
        elif id_ is not None:
            last.add(id_)
        else:
            more = many > _MOST_NAMING
    # Which of so many are looked at is chance: then the thing's own events are all.
    return count, more, set() if more else last


async def _last(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> tuple[Last | None, Marks]:
    """The newest event of these visible records that holds nothing the asker may not
    see, and what it is made from. Who did it is not said."""
    event = m.WorldEvent
    marks = event.data_rights.expression
    newest = await db.execute(
        select(event, m.WorldRef)
        .join(m.WorldRef, m.WorldRef.id == event.ref_id)
        .where(event.tenant_id == sight.tenant_id, one_of(event.ref_id, ids), visible(sight))
        .where(or_(marks.is_(None), holds_only(marks, sight.marks)))
        .order_by(event.happened_at.desc(), event.id.desc())
        .limit(1)
    )
    for happened, ref in newest.tuples():
        if (one := as_told(sight, ref)) is not None:
            said = happened.params
            by_agent = not happened.origin.startswith("source:")
            last = Last(
                *(one.kind, one.name, happened.what, happened.happened_at, by_agent),
                *(said.get("field"), said.get("to")),
            )
            return last, frozenset({one.mark, *entries_of(happened.data_rights)})
    return None, frozenset()


# --------------------------------------------------------------------- the pointer


async def pointers(
    db: AsyncSession, sight: WorldSight, ref_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, Pointer]:
    """Where records are and how to reach them, for those of `ref_ids` that are known to
    be seen: of an answer that was given in this sight, all of them. Asks no system."""
    rows = await db.scalars(
        select(m.WorldRef).where(one_of(m.WorldRef.id, ref_ids), askable(sight))
    )
    seen, _ = await known(db, sight, list(rows))
    if not seen:
        return {}
    await looked(db, sight)
    source = m.WorldSource
    found = await db.execute(
        select(source, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == source.connection_id)
        .where(one_of(source.id, {ref.source_id for ref in seen}))
    )
    at = {one.id: (one.target, mapped(conn)) for one, conn in found.tuples()}
    return {ref.id: _pointer(sight, ref, *at[ref.source_id]) for ref in seen}


def _pointer(
    sight: WorldSight,
    ref: SeenRef,
    target: str,
    found: tuple[ToolPackConnection, WorldDecl] | None,
) -> Pointer:
    tool, arguments, url = None, dict[str, Any](), None
    if found is not None:
        tool, arguments = _reading(*found, ref)
        if (look := sight.looks.get(ref.source_id)) is not None:
            url = look.url(sight, ref)
    system = sight.systems[ref.source_id]
    return Pointer(system, ref.entity, ref.record_id, tool, arguments, url, ref.mark, target)


def _reading(
    declared: ToolPackConnection, world: WorldDecl, ref: SeenRef
) -> tuple[str | None, dict[str, Any]]:
    """The call that reads the record, if it is one of the record's area alone."""
    from oc8.data_rights.areas import declared_call_areas
    from oc8.guardrails.record_source import lookup_spec

    if (spec := lookup_spec(declared.config)) is None:
        return None, {}
    arguments: dict[str, Any] = {spec.id_arg: as_id(ref.record_id)}
    if spec.entity_arg is not None:
        arguments[spec.entity_arg] = ref.entity
    if spec.fields_arg is not None:
        arguments[spec.fields_arg] = world.entities[ref.entity].required_fields
    areas = declared_call_areas(declared, spec.read_tool, arguments)
    if areas != frozenset({declared.data_areas[ref.entity]}):
        return None, {}
    return spec.read_tool, arguments


# --------------------------------------------------------------------- the queries


async def offered(
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent | None,
    run: m.AgentRun | None,
    own_login: bool,
    grant: DirectAccessView | None,
    ref_id: uuid.UUID,
) -> Offered | Nothing:
    """The queries about a record that the asker may run. `agent` and `own_login`: as
    `world_sight`; `run`: the agent's, whose version has the rules; `grant`: what the
    conversation granted Oscar, as loaded now (`load_direct_access`). He asks nothing
    without it, and nobody else needs one."""
    sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return _nothing(sight)
    asking = await _asking(db, sight, asker, agent, run, own_login, grant, ref)
    queries = (
        [
            Query(query.key, query.label, asking.translations(query.label), asking.kind_of(query))
            for query in asking.queries.values()
        ]
        if asking
        else []
    )
    made_from = _everything(sight) | {ref.mark}
    return Offered(queries, sorted(sight.silent), sight.by_own_login, made_from)


async def run_query(
    tenant_id: uuid.UUID,
    *,
    asker: Asker,
    agent: m.Agent | None,
    run: m.AgentRun | None,
    own_login: bool,
    grant: DirectAccessView | None,
    ref_id: uuid.UUID,
    key: str,
) -> QueryResult | Nothing:
    """Raises where `ask_map` did not count it (`UNCOUNTED`).

    What a query on offer (`offered`) finds for the record now, and for a company its
    addresses and people as far as the asker sees them. On sessions of its own: none is
    open while the system answers, and that it was asked stays in the audit."""
    from oc8.db.session import tenant_session

    if UNCOUNTED.get():
        raise RuntimeError("a query that was not counted: `ask_map` needs `query=True`")
    call: DeclaredCall | None = None
    problem: Problem | None = None
    async with tenant_session(tenant_id) as db:
        sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
        ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
        if ref is None:
            return _nothing(sight)
        asking = await _asking(db, sight, asker, agent, run, own_login, grant, ref)
        query = asking.queries.get(key) if asking else None
        if asking is None or query is None:
            return _nothing(sight)
        parts, capped = await _parts(db, sight, ref)
        about = [ref, *parts]
        capped, about = capped or len(about) > MOST_IDS, about[:MOST_IDS]
        ids = [as_id(one.record_id) for one in about]
        # The rules see the ids too.
        if not await asking.allows(query, ids):
            return _nothing(sight)
        try:
            call = await prepared(db, asking.source, query, login=asking.login, record_ids=ids)
        except WorldProblem as exc:
            # A sign-in that was renewed is stored all the same.
            problem = exc.code
    records: list[dict[str, Any]] = []
    more = False
    # Counted last: a call that cannot be made is none.
    if call is not None and not await asking.counts(query, ids):
        return _nothing(sight)
    outcome: str = problem or "aborted"
    try:
        if call is not None:
            page = await answer_to(call)
            records, more, outcome = page.records, page.total > len(page.records), "ok"
    except WorldProblem as exc:
        outcome = problem = exc.code
        if asking.hold is not None:
            await asking.hold.settle(succeeded=not never_reached_the_tool(exc))
    finally:
        async with tenant_session(tenant_id) as db:
            await _note(db, sight.member_id, asking, query, run, outcome)
    columns, rows = list[Column](), list[Row]()
    if problem is None and call is not None:
        async with tenant_session(tenant_id) as db:
            await looked(db, sight)
        look = sight.looks.get(ref.source_id, NO_LOOK)
        columns, cells = look.table(query.entity, call.arguments[call.page.fields], records)
        for record, of_it in zip(records, cells, strict=True):
            there = replace(ref, entity=query.entity, record_id=str(record["id"]))
            rows.append(Row(there.record_id, look.url(sight, there), of_it))
    own = asking.login.owner_member_id is not None
    area = asking.declared.data_areas[query.entity]
    owner = f"member:{sight.member_id}" if own else area
    mark = f"{asking.source.system_key}:{owner}"
    made_from = {mark, *(one.mark for one in about)}
    return QueryResult(
        sight.systems[ref.source_id],
        asking.kind_of(query),
        records,
        more,
        capped,
        problem,
        sorted(sight.silent),
        sight.by_own_login or own,
        sight.own_marks | made_from | (_everything(sight) if not records else frozenset()),
        query.entity,
        mark,
        asking.source.target,
        columns,
        rows,
    )


async def _note(
    db: AsyncSession,
    member_id: uuid.UUID | None,
    asking: _Asking,
    query: QueryDecl,
    run: m.AgentRun | None,
    outcome: str,
) -> None:
    """The query in the audit, as any call of a tool."""
    from oc8.audit.tool_calls import run_link
    from oc8.data_rights.asker import resolve_asker

    agent = asking.caller.agent
    if run is not None and (await resolve_asker(db, run)).kind == "automatic":
        member_id = None  # nobody asked for it, whoever's sight it has (`watch.whom`)
    member = await db.get(m.OrgMember, member_id) if member_id is not None else None
    # Not which record it was about: whoever reads the audit may not see it.
    resource = {
        "tool": query.tool,
        "connection": asking.caller.conn.name,
        "query": query.key,
        "login": "own" if asking.login.owner_member_id is not None else "organisation",
        "outcome": outcome,
    }
    if run is not None:
        resource |= run_link(run.id, run.context)
    if agent is not None and member_id is not None:
        resource["on_behalf_of"] = str(member_id)
    await append_event(
        db,
        tenant_id=asking.source.tenant_id,
        actor_type="operator" if agent is None else "agent",
        actor_id=member_id if agent is None else agent.id,
        category="tool_action",
        action="world.query",
        resource=resource,
        decision="allow",
        originating_operator=member.subject if member is not None else None,
    )


async def _parts(db: AsyncSession, sight: WorldSight, ref: SeenRef) -> tuple[list[SeenRef], bool]:
    """The addresses and people of a company that the asker sees, the newest first; one
    more than are asked about, if there are. Those that only their own login shows the
    system names, and whether it has more of them: how many a list of the map holds
    would tell of hidden ones."""
    link, part = m.WorldLink, m.WorldRef
    of_it = (
        select(part)
        .join(link, link.from_ref_id == part.id)
        .where(link.to_ref_id == ref.id, link.kind.in_(WITHIN_A_THING))
        .where(part.source_id == ref.source_id, part.entity == ref.entity, part.id != ref.id)
        .order_by(part.changed_there.desc(), part.id)
        .distinct()
    )
    rows = {row.id: row for row in await db.scalars(of_it.where(visible(sight)).limit(MOST_IDS))}
    more = False
    if sight.own:
        theirs, more = await parts_shown(db, sight, ref, most=MOST_IDS)
        rows |= {row.id: row for row in await db.scalars(of_it.where(one_of(part.id, theirs)))}
    seen = await confirmed(db, sight, list(rows.values()))
    # Whose it is, a bare one does not tell.
    return sorted((one for one in seen if not one.bare), key=_newest), more


def _newest(ref: SeenRef) -> tuple[float, uuid.UUID]:
    return -ref.changed_there.timestamp(), ref.id


# ------------------------------------------------------------ as a call of the asker


@dataclass(frozen=True)
class _Caller:
    """Who would make the call: the connection it goes through, and what decides it."""

    conn: m.McpConnection
    #: None: the person themselves, for whom no call is counted.
    agent: m.Agent | None
    #: Of an agent of a department.
    rules: GuardrailContext | None = None
    #: Of a person, also through Oscar: their departments that may use the system.
    departments: Sequence[tuple[uuid.UUID, ToolPolicy]] = ()
    #: What the person's own login may be used for, if they have one.
    own: ToolPolicy | None = None
    member_id: uuid.UUID | None = None
    narrowing: Mapping[str, Any] = field(default_factory=dict)
    threshold: float | None = None


@dataclass
class _Asking:
    """The queries about one record that may be run, and with which login."""

    db: AsyncSession
    asker: Asker
    source: m.WorldSource
    declared: ToolPackConnection
    world: WorldDecl
    caller: _Caller
    login: Login
    queries: dict[str, QueryDecl] = field(default_factory=dict)
    #: What the call took of the limits.
    hold: UsageHold | None = None

    def kind_of(self, query: QueryDecl) -> str:
        return self.world.entities[query.entity].kind

    def translations(self, text: str) -> dict[str, str]:
        from oc8.capas.discovery import find_plugin
        from oc8.capas.i18n import translations_for

        found = find_plugin(str((self.caller.conn.config or {}).get("_plugin_name", "")))
        return translations_for(found.i18n, text) if found is not None else {}

    async def allows(self, query: QueryDecl, ids: Sequence[int | str]) -> bool:
        """Whether the call would go through without anybody being asked."""
        from oc8.agent.tool_routing import qualified
        from oc8.capas.claude_hooks.runner import has_claude_hook
        from oc8.data_rights.areas import declared_call_areas
        from oc8.data_rights.decide import decide_data

        caller, arguments = self.caller, query_arguments(self.world, query, ids)
        # No hook runs here, so one that could block the call must not be passed over.
        # A run may know the tool by either name.
        if any(
            has_claude_hook(self.source.tenant_id, "PreToolUse", tool_name=name)
            for name in (query.tool, qualified(caller.conn.name, query.tool))
        ):
            return False
        if not _decided(caller, query.tool, arguments):
            return False
        own = self.login.owner_member_id is not None
        # What was released is the area of the kind. A call that nobody can place, as
        # one with ids that are texts, is of none.
        of_kind = frozenset({self.declared.data_areas[query.entity]})
        if not own and declared_call_areas(self.declared, query.tool, arguments) != of_kind:
            return False
        if caller.agent is None:
            return True
        # `sight` is no wider than its rules 1 to 5; that must hold for this call too.
        verdict = await decide_data(
            self.db,
            asker=self.asker,
            agent=caller.agent,
            conn=caller.conn,
            tool=query.tool,
            arguments=arguments,
            own_account=own,
        )
        return verdict.allowed

    async def full(self, query: QueryDecl, ids: Sequence[int | str]) -> bool:
        """Whether a limit on the number of calls is used up."""
        from oc8.agent.harness.stages.b_usage_limit import usage_full

        limits, agent = self._limits(query, ids), self.caller.agent
        if agent is None:
            return bool(limits)  # there is nobody whose calls are counted
        name = self.caller.conn.name
        return (
            await usage_full(
                tenant_id=agent.tenant_id, agent_id=agent.id, tool_key=name, limits=limits
            )
            is not None
        )

    async def counts(self, query: QueryDecl, ids: Sequence[int | str]) -> bool:
        """Count the call. False: a limit is used up."""
        from oc8.agent.harness.stages.b_usage_limit import reserve_usage

        limits, agent = self._limits(query, ids), self.caller.agent
        if agent is None:
            return not limits
        name = self.caller.conn.name
        self.hold = await reserve_usage(
            tenant_id=agent.tenant_id, agent_id=agent.id, tool_key=name, limits=limits
        )
        return self.hold.refusal is None

    def _limits(self, query: QueryDecl, ids: Sequence[int | str]) -> tuple[UsageLimit, ...]:
        from oc8.agent.bulk_calls import counted_limits
        from oc8.agent.harness.stages.b_direct_access import direct_limits
        from oc8.authz.pdp import usage_limits_for
        from oc8.guardrails.runtime import usage_limits

        caller, arguments = self.caller, query_arguments(self.world, query, ids)
        name, config = caller.conn.name, caller.conn.config or {}
        call: dict[str, Any] = {"config": config, "tool": query.tool, "arguments": arguments}
        if caller.rules is not None:
            return usage_limits(caller.rules, connection=name, tier="read", right="read", **call)
        policy = direct_limits(_view(caller), connection_key=name, narrowing=caller.narrowing)
        return counted_limits(lambda tool: usage_limits_for(policy, tool), **call)


async def _asking(
    db: AsyncSession,
    sight: WorldSight,
    asker: Asker,
    agent: m.Agent | None,
    run: m.AgentRun | None,
    own_login: bool,
    grant: DirectAccessView | None,
    ref: SeenRef,
) -> _Asking | None:
    from oc8.connections.integrations import integration_of_row

    source = await db.get_one(m.WorldSource, ref.source_id)
    conn = await db.get_one(m.McpConnection, source.connection_id)
    found, integration = mapped(conn), integration_of_row(conn)
    if found is None or integration is None:
        return None
    declared, world = found
    callers = await _callers(db, sight, asker, agent, run, own_login, conn.name)
    caller = callers[0] if callers else None
    if caller is None or mapped(caller.conn) != found:
        return None
    if caller.agent is not None and caller.agent.is_tenant_assistant:
        # Of this conversation: that the person may use the system is not enough.
        if grant is None or grant.member_id != sight.member_id or not grant.reaches(conn.name):
            return None
    login = await _login(db, sight, asker, own_login, caller, integration, source)
    if login is None:
        return None
    if login.owner_member_id is None and caller.own is not None:
        # The organisation's: what the person may do with their own says nothing of it. For
        # Oscar it takes an access the person allowed.
        if caller.agent is not None and (grant is None or conn.name not in grant.granted):
            return None
        caller = replace(caller, own=None)
    asking = _Asking(db, asker, source, declared, world, caller, login)
    open_to_it = sight.kinds.get(source.id, frozenset())
    if login.owner_member_id is not None:
        open_to_it = _reached(sight, source.id)
    for query in world.queries:
        # How another tool answers, nobody declares.
        if query.of != ref.entity or query.tool != world.list_tool:
            continue
        ids = [as_id(ref.record_id)]
        if (
            query.entity in open_to_it
            and await asking.allows(query, ids)
            and not await asking.full(query, ids)
        ):
            asking.queries[query.key] = query
    return asking


async def _callers(
    db: AsyncSession,
    sight: WorldSight,
    asker: Asker,
    agent: m.Agent | None,
    run: m.AgentRun | None,
    own_login: bool,
    name: str | None = None,
) -> list[_Caller]:
    """Who would make a call through each system, or that of `name`. A system is missing
    where a call through it would not get as far as its rules."""
    from oc8.agents.versioning import resolve_version
    from oc8.authz.pdp import ToolPolicy
    from oc8.connections.blocked import load_blocks
    from oc8.connections.usable import (
        agent_connections,
        direct_connection,
        member_departments_for,
        member_usable_tool_keys,
        own_connection,
        own_login_keys,
    )
    from oc8.guardrails.runtime import load_guardrail_context, threshold_of

    if asker.kind == "person" and sight.member_id is None:
        return []  # gone
    payload: dict[str, Any] = {}
    if agent is not None:
        # As stored now: a run holds its agent for as long as it works.
        agent = await db.get(m.Agent, agent.id, populate_existing=True)
        if agent is None or agent.deleted_at is not None:
            return []
        payload = await resolve_version(db, run, agent)
    if agent is None or agent.is_tenant_assistant:
        # What Oscar may do for a person who is there is what they may do themselves, and
        # what their own login to a system opens to him without a department.
        if sight.member_id is None or not own_login:
            return []
        callers = []
        of_their_own: list[str] = []
        blocks = None
        if agent is not None:
            blocks = await load_blocks(db, sight.tenant_id)
            of_their_own = await own_login_keys(db, member_id=sight.member_id, blocks=blocks)
        keys = [name] if name else await member_usable_tool_keys(db, member_id=sight.member_id)
        if not name:
            keys = [*keys, *(one for one in of_their_own if one not in keys)]
        blocked = blocks.of_keys(keys) if blocks is not None else {}
        for key in keys:
            if key in blocked:
                continue
            is_own = key in of_their_own
            departments = await member_departments_for(db, member_id=sight.member_id, tool_key=key)
            conn = (
                await own_connection(db, tenant_id=sight.tenant_id, tool_key=key, store=False)
                if is_own
                else await direct_connection(
                    db,
                    tenant_id=sight.tenant_id,
                    tool_key=key,
                    departments=departments,
                    right="read",
                    store=False,
                )
            )
            if conn is not None and not (blocks is not None and blocks.of(conn)):
                caller = _Caller(
                    conn,
                    agent,
                    departments=departments,
                    member_id=sight.member_id,
                    own=ToolPolicy(enabled=True, read=True) if is_own else None,
                    narrowing=payload.get("narrowing") or {},
                    threshold=threshold_of(payload.get("presentation")),
                )
                callers.append(caller)
        return callers
    department = await db.get_one(m.Department, agent.department_id)
    if department.kind == DEPARTMENT_KIND_PERSONAL and (
        sight.member_id is None or department.owner_member_id != sight.member_id
    ):
        return []  # it answers its owner only
    conns = await agent_connections(db, agent, names={name} if name else None)
    if not conns:
        return []
    rules = await load_guardrail_context(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        payload=payload,
        frame=department.frame or {},
        agent_threshold_eur=threshold_of(payload.get("presentation")),
    )
    return [_Caller(conn, agent, rules) for conn in conns]


async def _login(
    db: AsyncSession,
    sight: WorldSight,
    asker: Asker,
    own_login: bool,
    caller: _Caller,
    integration: Integration,
    source: m.WorldSource | None,
) -> Login | None:
    """The person's own login, else the one of the organisation that the call would run
    with. None where that leads to other records than those of `source`: their ids would
    mean others there."""
    from oc8.connections import login as logins
    from oc8.connections.access import (
        ConnectionRequired,
        live_chat,
        resolve_direct_access,
        resolve_tool_access,
    )
    from oc8.connections.blocked import load_blocks
    from oc8.data_rights.asker import UNIDENTIFIED

    conn = caller.conn
    blocks = await load_blocks(db, sight.tenant_id) if own_login else None
    if sight.member_id is not None and own_login:
        choice = await logins.own_login(db, integration, sight.member_id, blocks=blocks)
        own = choice and (choice.credential or choice.oauth_connection)
        if own and (source is None or leads_to(conn, own, source)):
            return own
    try:
        if caller.rules is None or caller.agent is None:
            assert caller.member_id is not None
            access = await resolve_direct_access(
                db, member_id=caller.member_id, conn=conn, right="read", blocks=blocks
            )
        else:
            run = live_chat(caller.agent, sight.member_id if own_login else None)
            asker = asker if own_login else UNIDENTIFIED
            access = await resolve_tool_access(
                db, run=run, agent=caller.agent, conn=conn, asker=asker
            )
        login = access.oauth_connection or access.credential
        if login is None:
            config = conn.config or {}
            login = await organisation_login(
                db,
                conn,
                credential_id=conn.credential_id,
                oauth_connection_id=uuid_or_none(config.get("oauth_connection_id")),
            )
    except (ConnectionRequired, PermissionError, WorldProblem):
        return None
    if login.owner_member_id is not None:
        return None
    return login if source is None or leads_to(conn, login, source) else None


def _view(caller: _Caller) -> Any:
    from oc8.agent.harness.stages.b_direct_access import DirectAccessView

    name, lent = caller.conn.name, tuple(caller.departments)
    if caller.own is None:
        return DirectAccessView(caller.member_id, {name: lent})
    return DirectAccessView(caller.member_id, own={name: caller.own}, lending={name: lent})


def _decided(caller: _Caller, tool: str, arguments: Mapping[str, Any]) -> bool:
    """Whether the rules that would decide the call allow it."""
    from oc8.agent.harness.stages.b_direct_access import direct_access_decision
    from oc8.agent.harness.stages.b_risk_tier import classify_tier
    from oc8.agent.mcp_auth import mcp_auth
    from oc8.agent.tool_semantics import extract_attributes, extract_value
    from oc8.authz.pdp import Effect, required_right
    from oc8.guardrails.lookup import read_decision

    conn, auth = caller.conn, mcp_auth(caller.conn)
    config = conn.config or {}
    tier = classify_tier(
        tool,
        scopes=auth.tool_scopes,
        config=config,
        annotations=None,
        arguments=dict(arguments),
        core=False,
    )
    if tier != "read" or required_right(tool, auth.tool_scopes) != "read":
        return False
    specs = auth.guardrail_attribute_specs
    if caller.rules is None:
        applicable = [spec for spec in specs if not spec.get("tools") or tool in spec["tools"]]
        decision = direct_access_decision(
            _view(caller),
            connection_key=conn.name,
            tool=tool,
            scopes=auth.tool_scopes,
            value=extract_value(dict(arguments), auth.value_spec),
            attributes=extract_attributes(dict(arguments), applicable),
            extra_thresholds=(caller.threshold,),
            narrowing=caller.narrowing,
        )
        return decision.effect is Effect.ALLOW
    # As the map judges its own list (`sight._may_read`): what a rule on the tool itself
    # asks for it has, and a call that leaves it out is in doubt.
    asked = {
        condition.field.path.partition(".")[0]
        for rule in caller.rules.rules.rules
        if (rule.scope.connection, rule.scope.tool) == (conn.name, tool)
        for condition in rule.conditions
        if condition.field.path
    }
    decision = read_decision(
        caller.rules,
        connection=conn.name,
        read_tool=tool,
        config=config,
        arguments=arguments,
        input_schema={"properties": {name: {} for name in asked | arguments.keys()}},
        value_spec=auth.value_spec,
        attribute_specs=specs,
    )
    return decision.effect is Effect.ALLOW


__all__ = [
    "MOST_IDS",
    "Nothing",
    "Offered",
    "Pointer",
    "Query",
    "QueryResult",
    "SystemEntry",
    "SystemMap",
    "offered",
    "pointers",
    "run_query",
    "system_map",
]
