"""Who sees which records of the map.

One rule with the rest of the product (`data_rights`): an area released to a
department of the asker, or their own login, with which the system itself is asked.
Being an administrator shows nothing.

Whether something hidden exists is never said, nor to be told from what else is:
`world.read` counts, orders and names only what passed here. A system a person has a
login to is asked with every question, also when nothing is left to ask about, so
that neither "no answer" nor the time tells that there was something.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

import redis.asyncio as redis
from sqlalchemy import ColumnElement, and_, exists, func, not_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.config import get_settings
from oc8.data_rights.areas import declared_areas
from oc8.data_rights.releases import (
    Released,
    areas_through_agents,
    live_member,
    released_by_name,
    shared_names,
    team_departments,
)
from oc8.data_rights.touched import OUTSIDE_WORDS, UNPLACED, system_key, systems_in_use
from oc8.db.lists import one_of
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, DEPARTMENT_KIND_STANDARD
from oc8.world.contract import WITHIN_A_THING
from oc8.world.fetch import LoginCheck, fetch_page
from oc8.world.problems import WorldProblem
from oc8.world.sources import Login, mapped, place_of
from oc8.world.translate import as_id

if TYPE_CHECKING:
    from oc8.authz.scope import DepartmentScope
    from oc8.data_rights.asker import Asker

logger = logging.getLogger(__name__)

#: How long the systems may take over one question, all of them together.
WITHIN_S: Final = 3.0
#: How long the answer of a system for a person's login holds.
KEPT_S: Final = 300
#: The most records one step of a question asks the systems about.
MOST_ASKED: Final = 300
#: A cache that hangs must not use up the time of the question.
_REDIS_TIMEOUT_S: Final = 0.5
#: The id of no record, asked about where there is nothing to ask.
_NO_RECORD: Final = "0"

#: Of a source, its kind of record and the record's id.
_Name = tuple[uuid.UUID, str, str]


@dataclass
class _Asking:
    """What the systems have said so far of one question."""

    ends: float | None = None
    said: dict[_Name, bool] = field(default_factory=dict)
    asked: set[uuid.UUID] = field(default_factory=set)
    silent: set[uuid.UUID] = field(default_factory=set)


@dataclass(frozen=True)
class WorldSight:
    """What one asker sees of the map, looked up anew for every question: a release
    or a login that was taken away counts at once."""

    tenant_id: uuid.UUID
    #: May be seen without asking the system: `<system_key>:<area>`.
    entries: frozenset[str] = frozenset()
    #: By `system_key`, the person's own login, where it leads to the place the
    #: records are from.
    own_logins: Mapping[str, Login] = field(default_factory=dict)
    #: The sources these logins are for.
    own_sources: Mapping[uuid.UUID, m.WorldSource] = field(default_factory=dict)
    #: What a run may have read whose work the asker may hear of.
    marks: frozenset[str] = frozenset()
    #: Of every source, the system and place an id is of, and the system's name.
    places: Mapping[uuid.UUID, tuple[str, str]] = field(default_factory=dict)
    systems: Mapping[uuid.UUID, str] = field(default_factory=dict)
    #: Somebody of the organisation, or its own work: every member may know the
    #: names of the others.
    inside: bool = False
    #: Where the person may look, or else the agent's own department.
    scope: DepartmentScope | None = None
    department_id: uuid.UUID | None = None
    asking: _Asking = field(default_factory=_Asking)

    def names_agents_of(self, department_id: uuid.UUID | None) -> bool:
        if self.scope is not None:
            return self.scope.may_view(department_id)
        return department_id is not None and department_id == self.department_id

    @property
    def silent(self) -> frozenset[str]:
        """The names of the systems that did not answer."""
        return frozenset(self.systems[source_id] for source_id in self.asking.silent)


# ------------------------------------------------------------- what is released


@dataclass(frozen=True)
class _Granted:
    entries: frozenset[str] = frozenset()
    #: The names of the systems the asker's own login may be used for. None: all.
    own: frozenset[str] | None = frozenset()
    #: The person hears of what their own login read.
    themselves: bool = False


async def world_sight(db: AsyncSession, *, asker: Asker, agent: m.Agent | None) -> WorldSight:
    """What `asker` sees, `agent` asking for them. Without a person it is what the
    agent's department has, or outside people are told by it."""
    from oc8.authz.scope import scope_for_member

    tenant_id = await _tenant(db)
    # The conditions here look dear to the planner and are not: compiling them takes
    # longer than most of these queries. Not `jit = off`: see `backup.archive`.
    await db.execute(select(func.set_config("jit_above_cost", "-1", True)))
    member = None
    if asker.kind == "person" and asker.member_id is not None:
        member = await live_member(db, asker.member_id)
        if member is None:
            return WorldSight(tenant_id)
    department = None
    if agent is not None:
        found = await _agent(db, agent.id)
        if found is None:
            return WorldSight(tenant_id)
        agent, department = found
        if department.kind == DEPARTMENT_KIND_PERSONAL and (
            member is None or department.owner_member_id != member.id
        ):
            return WorldSight(tenant_id)  # it answers its owner only
    elif member is None:
        return WorldSight(tenant_id)
    systems = await systems_in_use(db, tenant_id)
    granted = await _granted(db, systems, asker, member, agent, department)
    sources = (
        await db.execute(
            select(m.WorldSource, m.McpConnection)
            .join(m.McpConnection, m.McpConnection.id == m.WorldSource.connection_id)
            .where(m.WorldSource.tenant_id == tenant_id)
            .order_by(m.WorldSource.id)
        )
    ).tuples()
    own_logins: dict[str, Login] = {}
    own_sources: dict[uuid.UUID, m.WorldSource] = {}
    places: dict[uuid.UUID, tuple[str, str]] = {}
    names: dict[uuid.UUID, str] = {}
    for source, conn in sources.all():
        places[source.id], names[source.id] = (source.system_key, source.target), conn.name
        if member is None or (granted.own is not None and conn.name not in granted.own):
            continue
        if (login := await _own_login(db, source, conn, member.id)) is not None:
            own_logins[source.system_key], own_sources[source.id] = login, source
    inside = member is not None or asker.kind == "automatic"
    marks = set(granted.entries)
    if inside:
        marks.add(OUTSIDE_WORDS)
    if member is not None and granted.themselves:
        marks |= {f"{key}:member:{member.id}" for key in systems}
    return WorldSight(
        tenant_id,
        entries=granted.entries,
        own_logins=own_logins,
        own_sources=own_sources,
        marks=frozenset(marks),
        places=places,
        systems=names,
        inside=inside,
        scope=await scope_for_member(db, member) if member is not None else None,
        department_id=department.id if inside and department is not None else None,
    )


async def _tenant(db: AsyncSession) -> uuid.UUID:
    """The organisation the session is bound to: its rows are all there are."""
    return uuid.UUID(await db.scalar(text("SELECT current_setting('app.tenant_id')")))


async def _agent(db: AsyncSession, agent_id: uuid.UUID) -> tuple[m.Agent, m.Department] | None:
    """The agent and its department as stored now, unless either is gone."""
    found = await db.execute(
        select(m.Agent, m.Department)
        .join(m.Department, m.Department.id == m.Agent.department_id)
        .where(
            m.Agent.id == agent_id, m.Agent.deleted_at.is_(None), m.Department.deleted_at.is_(None)
        )
        .execution_options(populate_existing=True)
    )
    row = found.tuples().one_or_none()
    return None if row is None else (row[0], row[1])


async def _granted(
    db: AsyncSession,
    systems: Mapping[str, list[m.McpConnection]],
    asker: Asker,
    member: m.OrgMember | None,
    agent: m.Agent | None,
    department: m.Department | None,
) -> _Granted:
    """Rules 4 and 5 of `decide_data`: what is released to the departments of the
    asker, and what the agent is released to tell them. Never its rules 3 and 6:
    nobody's rights and an agent's review open calls, not the map.

    Through an agent it is the smaller of both: what the person's departments have
    and the agent's too, and beyond that only what an administrator released the
    agent itself for. Oscar has exactly the rights of the person he works for."""
    names = {conn.name for conns in systems.values() for conn in conns}
    theirs = await team_departments(db, member) if member is not None else frozenset()

    async def of(departments: frozenset[uuid.UUID]) -> frozenset[str]:
        found = await released_by_name(
            db,
            tenant_id=(member or agent).tenant_id,  # type: ignore[union-attr]
            names=names,
            departments=departments,
        )
        return _covered(systems, found)

    if agent is None or department is None or (member is not None and agent.is_tenant_assistant):
        return _Granted(await of(theirs), own=None, themselves=True)
    own_team = department.kind == DEPARTMENT_KIND_STANDARD
    of_agent = await of(frozenset({department.id})) if own_team else frozenset()
    if asker.kind == "automatic":
        return _Granted(of_agent)
    if member is None and not asker.outside:
        return _Granted()
    # A release of the agent is of what it can reach, and so is a login through it.
    from oc8.connections.usable import agent_connections

    reached = frozenset(conn.name for conn in await agent_connections(db, agent, names=names))
    shared = await shared_names(db, agent.tenant_id, reached)
    through = await areas_through_agents(
        db,
        tenant_id=agent.tenant_id,
        agent_ids=[agent.id],
        department_ids=None if member is None else theirs,
    )
    told = _covered(
        systems,
        {
            name: Released(through_agent=areas)
            for (_, name), areas in through.items()
            if name in reached - shared
        },
    )
    if member is None:
        return _Granted(told)
    return _Granted(told | (await of(theirs) & of_agent), own=reached)


def _covered(
    systems: Mapping[str, list[m.McpConnection]], released: Mapping[str, Released]
) -> frozenset[str]:
    """The entries of the areas that are released, under any name of the system."""
    entries: set[str] = set()
    for key, conns in systems.items():
        for conn in conns:
            if (found := released.get(conn.name)) is None:
                continue
            areas = [area for area in declared_areas(conn) if found.covers(frozenset({area}))]
            entries |= {f"{key}:{area}" for area in areas}
            if found.covers(None):
                entries.add(f"{key}:{UNPLACED}")
    return frozenset(entries)


async def _own_login(
    db: AsyncSession, source: m.WorldSource, conn: m.McpConnection, member_id: uuid.UUID
) -> Login | None:
    """The person's own login, if it leads to where the source's records are from:
    the same id means another record in another database."""
    from oc8.connections.integrations import integration_enabled, integration_of_row
    from oc8.connections.login import own_login

    integration = integration_of_row(conn)
    if (
        integration is None
        or mapped(conn) is None
        or not await integration_enabled(db, integration)
    ):
        return None
    choice = await own_login(db, integration, member_id)
    login = choice and (choice.credential or choice.oauth_connection)
    if not login or (system_key(conn), place_of(conn, login)) != (source.system_key, source.target):
        return None
    return login


# ------------------------------------------------------------ which records are


def visible(sight: WorldSight, ref: Any = m.WorldRef) -> ColumnElement[bool]:
    """The queried reference may be seen without asking its system. A private person
    is on the map only because another record names them, so only who sees such a
    record sees them: they would tell of it."""
    return and_(
        ref.tenant_id == sight.tenant_id,
        one_of(ref.entry, sorted(sight.entries)),
        or_(
            not_(ref.only_when_named),
            _named(ref, lambda namer: one_of(namer.entry, sorted(sight.entries))),
        ),
    )


def askable(sight: WorldSight, ref: Any = m.WorldRef) -> ColumnElement[bool]:
    """The queried reference may be seen, or the person's login has to say
    (`confirmed`). Nothing of such a row may get out before."""
    if not sight.own_sources:
        return visible(sight, ref)
    own = and_(ref.tenant_id == sight.tenant_id, one_of(ref.source_id, sight.own_sources))
    return or_(visible(sight, ref), own)


def _named(ref: Any, seen: Any) -> ColumnElement[bool]:
    """Another record names the reference, or an address or employee of it, and
    `seen` holds for that record."""

    def by_another(named: Any) -> ColumnElement[bool]:
        link, namer = aliased(m.WorldLink), aliased(m.WorldRef)
        return exists().where(
            link.to_ref_id == named,
            link.kind.not_in(WITHIN_A_THING),
            namer.id == link.from_ref_id,
            seen(namer),
        )

    part = aliased(m.WorldLink)
    through = exists().where(
        part.to_ref_id == ref.id, part.kind.in_(WITHIN_A_THING), by_another(part.from_ref_id)
    )
    return or_(by_another(ref.id), through)


async def confirmed(
    db: AsyncSession, sight: WorldSight, refs: Sequence[m.WorldRef]
) -> tuple[list[m.WorldRef], frozenset[str]]:
    """Those of `refs` the asker may see, in their order, and the names of the systems
    that did not answer: what only those could confirm is left out."""
    ids = [ref.id for ref in refs]
    free = set(
        await db.scalars(select(m.WorldRef.id).where(one_of(m.WorldRef.id, ids), visible(sight)))
    )
    rest = [ref for ref in refs if ref.id not in free and ref.source_id in sight.own_sources]
    await _ask(db, sight, [ref for ref in rest if ref.entry not in sight.entries])
    shown = {ref.id for ref in rest if ref.entry in sight.entries or _said(sight, ref)}
    if waiting := [ref.id for ref in rest if ref.id in shown and ref.only_when_named]:
        shown -= set(waiting) - await _named_visibly(db, sight, waiting)
    # Also where nothing was left to ask.
    await _ask_everywhere(db, sight)
    return [ref for ref in refs if ref.id in free or ref.id in shown], sight.silent


def _said(sight: WorldSight, ref: m.WorldRef) -> bool:
    return sight.asking.said.get((ref.source_id, ref.entity, ref.record_id), False)


async def _named_visibly(
    db: AsyncSession, sight: WorldSight, ids: Collection[uuid.UUID]
) -> set[uuid.UUID]:
    """Those of `ids` that a record names which the asker may see."""
    link, part, namer = aliased(m.WorldLink), aliased(m.WorldLink), m.WorldRef
    direct = select(link.to_ref_id.label("named"), link.from_ref_id.label("namer")).where(
        one_of(link.to_ref_id, ids), link.kind.not_in(WITHIN_A_THING)
    )
    through = (
        select(part.to_ref_id, link.from_ref_id)
        .join(link, link.to_ref_id == part.from_ref_id)
        .where(
            one_of(part.to_ref_id, ids),
            part.kind.in_(WITHIN_A_THING),
            link.kind.not_in(WITHIN_A_THING),
        )
    )
    by = direct.union(through).subquery()
    rows = (
        await db.execute(
            select(by.c.named, namer)
            .join(namer, namer.id == by.c.namer)
            .where(askable(sight), not_(namer.only_when_named))
            .order_by(namer.changed_there.desc(), namer.id)
            .limit(MOST_ASKED)
        )
    ).tuples()
    pairs = rows.all()
    await _ask(db, sight, [ref for _, ref in pairs if ref.entry not in sight.entries])
    return {named for named, ref in pairs if ref.entry in sight.entries or _said(sight, ref)}


# --------------------------------------------------- asking with a person's login


async def _ask(db: AsyncSession, sight: WorldSight, refs: Iterable[m.WorldRef]) -> None:
    """Find out which of `refs` the system shows to the person's own login."""
    asking = sight.asking
    names = {(ref.source_id, ref.entity, ref.record_id) for ref in refs} - asking.said.keys()
    names -= {name for name in names if name[0] in asking.silent}
    if not names:
        return
    asking.said |= await _kept(sight, names)
    by: dict[uuid.UUID, dict[str, list[str]]] = {}
    for source_id, entity, record_id in sorted(names - asking.said.keys()):
        by.setdefault(source_id, {}).setdefault(entity, []).append(record_id)
    for n, (source_id, kinds) in enumerate(by.items()):
        # One system must not use up the time of the next.
        until = time.monotonic() + _left(asking) / (len(by) - n)
        await _ask_source(db, sight, source_id, kinds, until)


async def _ask_everywhere(db: AsyncSession, sight: WorldSight) -> None:
    """Every system the person has a login to, also with nothing to ask about."""
    asking = sight.asking
    waiting = [id_ for id_ in sight.own_sources if id_ not in asking.asked | asking.silent]
    for n, source_id in enumerate(waiting):
        until = time.monotonic() + _left(asking) / (len(waiting) - n)
        await _ask_source(db, sight, source_id, {}, until)


def _left(asking: _Asking) -> float:
    now = time.monotonic()
    if asking.ends is None:
        asking.ends = now + WITHIN_S
    return max(asking.ends - now, 0)


async def _ask_source(
    db: AsyncSession,
    sight: WorldSight,
    source_id: uuid.UUID,
    kinds: Mapping[str, list[str]],
    until: float,
) -> None:
    source = sight.own_sources[source_id]
    login = sight.own_logins[source.system_key]
    conn = await db.get(m.McpConnection, source.connection_id)
    found = mapped(conn) if conn is not None else None
    said: dict[_Name, bool] = {}
    sight.asking.asked.add(source_id)
    try:
        if found is None:
            sight.asking.silent.add(source_id)
            return
        world, check = found[1], LoginCheck()
        # A kind the capa no longer declares is one the login does not open.
        asks = [(kind, ids) for kind, ids in kinds.items() if kind in world.entities]
        for entity, ids in asks or [(next(iter(world.entities)), [_NO_RECORD])]:
            for at in range(0, len(ids), world.page.size):
                some = ids[at : at + world.page.size]
                shown: set[str] = set()
                try:
                    page = await fetch_page(
                        db,
                        source,
                        entity,
                        login=login,
                        where=[["id", "in", [as_id(id_) for id_ in some]]],
                        order="id",
                        offset=0,
                        limit=world.page.size,
                        check=check,
                        deadline=until,
                        times_only=True,
                    )
                    shown = {str(record["id"]) for record in page.records}
                except WorldProblem as exc:
                    # That is an answer: nothing of the kind is open to them.
                    if exc.code != "kind_not_readable":
                        raise
                said |= {(source_id, entity, id_): id_ in shown for id_ in some}
    except WorldProblem as exc:
        logger.info("map: %s does not say what a login sees: %s", source_id, exc.code)
        sight.asking.silent.add(source_id)
    said = {name: yes for name, yes in said.items() if name[2] != _NO_RECORD}
    sight.asking.said |= said
    await _keep(sight, said)


def _key(sight: WorldSight, name: _Name) -> str:
    """With everything that says whose answer it is: another login, an edited one or
    another place is asked anew."""
    source_id, entity, record_id = name
    system, target = sight.places[source_id]
    login = sight.own_logins[system]
    edited = login.updated_at.astimezone(dt.UTC).isoformat()
    asked_as = (login.id, edited, source_id, target, entity, record_id)
    return ":".join(map(str, ("oc8:world:seen", sight.tenant_id, *asked_as)))


def _redis() -> redis.Redis:
    return redis.from_url(
        get_settings().redis_url,
        decode_responses=True,
        socket_connect_timeout=_REDIS_TIMEOUT_S,
        socket_timeout=_REDIS_TIMEOUT_S,
    )


async def _kept(sight: WorldSight, names: Collection[_Name]) -> dict[_Name, bool]:
    """What the login was told in the last minutes; nothing when the cache is away."""
    listed = list(names)
    client = _redis()
    try:
        values = await client.mget([_key(sight, name) for name in listed])
    except (redis.RedisError, OSError) as exc:
        logger.warning("map: no kept answers: %s", type(exc).__name__)
        return {}
    finally:
        await client.aclose()
    return {n: v == "1" for n, v in zip(listed, values, strict=True) if v in ("0", "1")}


async def _keep(sight: WorldSight, said: Mapping[_Name, bool]) -> None:
    if not said:
        return
    client = _redis()
    try:
        async with client.pipeline(transaction=False) as pipe:
            for name, yes in said.items():
                pipe.set(_key(sight, name), "1" if yes else "0", ex=KEPT_S)
            await pipe.execute()
    except (redis.RedisError, OSError) as exc:
        logger.warning("map: an answer was not kept: %s", type(exc).__name__)
    finally:
        await client.aclose()


__all__ = ["MOST_ASKED", "WorldSight", "askable", "confirmed", "visible", "world_sight"]
