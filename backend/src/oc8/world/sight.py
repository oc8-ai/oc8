"""Who sees which records of the map.

One rule with the rest of the product (`data_rights`): an area released to a
department of the asker, or their own login, with which the system itself is asked.
Being an administrator shows nothing. A release opens the records of the place that
the login it stands for leads to: the name of a system does not say which database.

Whether something hidden exists is never said, nor to be told from what else is:
`world.read` counts, orders and names only what passed here. A system a person has a
login to is asked with every step of a question about all the kinds that by its
declaration may matter there, also when nothing is left to ask about, so that neither
"no answer" nor the time tells that there was something. For the same reason such an
answer always says that it rests on the login, never that something is missing.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import time
import typing
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

import redis.asyncio as redis
from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Text,
    and_,
    cast,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oc8 import models as m
from oc8.config import get_settings
from oc8.data_rights.areas import declared_areas
from oc8.data_rights.releases import (
    Released,
    areas_by_department,
    areas_through_agents,
    live_member,
    shared_names,
    team_departments,
)
from oc8.data_rights.touched import (
    COLLEAGUES,
    OUTSIDE_WORDS,
    UNPLACED,
    system_in,
    system_key,
    systems_in_use,
)
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.models.core import DEPARTMENT_KIND_PERSONAL, DEPARTMENT_KIND_STANDARD
from oc8.world.contract import WITHIN_A_THING, all_of
from oc8.world.fetch import NO_RECORD, NOTHING, Level, Question, Shown, look, open_sessions
from oc8.world.keys import RULES
from oc8.world.own import OWN_MARK
from oc8.world.own.refused import is_refused, note_refused
from oc8.world.sources import (
    Login,
    SourceRefused,
    leads_to,
    mapped,
    organisation_login,
    place_of,
)
from oc8.world.translate import as_id

if TYPE_CHECKING:
    from oc8.authz.scope import DepartmentScope
    from oc8.connections.blocked import Blocks
    from oc8.connections.integrations import Integration
    from oc8.data_rights.asker import Asker
    from oc8.guardrails.runtime import GuardrailContext
    from oc8.world.contract import WorldDecl
    from oc8.world.looks import Look

logger = logging.getLogger(__name__)

#: How long the systems may take over one question, all of them together, once the
#: sessions of the person's logins are open; and how long opening these may take.
WITHIN_S: Final = 10.0
OPENS_WITHIN_S: Final = 10.0
#: How long the answer of a system for a person's login holds.
KEPT_S: Final = 300
#: The most visible records one step of a question looks at.
MOST_ASKED: Final = 300
#: A step may take its share of the time that is left, so that a system that hangs does
#: not use up that of the steps after it, and never less than this. Now and then one call
#: of many takes 2 to 3 s, and to cut it off costs more than itself: its session is closed,
#: and the next step waits for another to open.
_STEP_S: Final = 5.0
#: A cache that hangs is asked once in a question.
_REDIS_WITHIN_S: Final = 0.2
#: The most records of a kind that a step may be told of: those it asks about, and those
#: that name private persons. Not more for more it asks about, as hidden ones are among
#: these.
_MOST_TOLD: Final = 2000
#: The most keys of each rule that a system is asked for in one step. It looks through
#: all its records for each.
_MOST_KEYS: Final = 20

#: A rule and a value (`world.joins`).
Key = tuple[str, str]
#: Of a source, its kind of record and the record's id.
_Name = tuple[uuid.UUID, str, str]
#: What a login is shown of a record.
_Told = Level | Literal["nothing"]
#: The most first.
_TOLD: Final = ("whole", "required", "bare", "nothing")


@dataclass
class _Asking:
    """What the systems have said so far of one question."""

    #: None: `WITHIN_S`.
    within_s: float | None = None
    ends: float | None = None
    #: By when the systems have to be done with the whole question, the opening of their
    #: sessions included, whatever the other limits say; by the clock of `monotonic`.
    until: float | None = None
    #: How many more steps it has at most, unless what it finds leads further.
    steps: int = 1
    said: dict[_Name, _Told] = field(default_factory=dict)
    #: Kinds that are not asked about again: nothing of them is open to the login, or
    #: they did not answer.
    closed: set[tuple[uuid.UUID, str]] = field(default_factory=set)
    #: The systems that left a step without its whole answer. How many steps a question
    #: takes, and what each asks for, hangs on nothing hidden: nor does this.
    silent: set[uuid.UUID] = field(default_factory=set)
    #: Private persons, and whether something visible names them.
    named: dict[uuid.UUID, bool] = field(default_factory=dict)
    #: Those the newest records of the person's own name; None: not asked yet.
    persons: set[uuid.UUID] | None = None
    #: The keys of private persons the systems found for a search, whether they are on
    #: the map or not: that they are there would tell that something names them.
    waiting: set[Key] = field(default_factory=set)
    no_cache: bool = False
    #: A login of theirs that was refused is not tried (`own.refused`), and its system is as
    #: silent. For what asks again and again, and while they are away.
    spares_refused: bool = False
    #: The systems whose login was found to be refused.
    refused: set[uuid.UUID] = field(default_factory=set)


@dataclass(frozen=True)
class Own:
    """A source the asker has a login of their own to."""

    source: m.WorldSource
    login: Login
    world: WorldDecl
    #: The kinds of record that nothing released shows: the system says.
    kinds: tuple[str, ...]

    def fields_of(self, entity: str) -> str:
        """What confirming asks for, as one word."""
        decl = self.world.entities[entity]
        fields = [decl.fields, decl.required_fields, decl.name_fields]
        return hashlib.sha256(repr(fields).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class SeenRef:
    """A record as the asker may see it. Only this module makes one, and an answer is
    built of nothing else: what their login may not read is not in it."""

    id: uuid.UUID
    source_id: uuid.UUID
    entity: str
    record_id: str
    kind: str
    name: str
    changed_there: dt.datetime
    #: What a run holds that puts it into words, as `data_rights.touched` notes it.
    mark: str
    status: str | None = None
    is_open: bool | None = None
    archived: bool = False
    due_on: dt.date | None = None
    created_there: dt.datetime | None = None
    facts: Mapping[str, Any] = field(default_factory=dict)
    roles: Sequence[str] = ()
    #: Nothing but which record it is: neither what it names nor what its system
    #: tells of it, nor its keys.
    bare: bool = False
    #: Fields that the login may not read, and the rules of keys that are in them.
    lacks: frozenset[str] = frozenset()
    closed_keys: frozenset[str] = frozenset()

    def tells(self, rule: str) -> bool:
        """Whether its key of this rule is known."""
        return not self.bare and rule not in self.closed_keys


@dataclass(frozen=True)
class WorldSight:
    """What one asker sees of the map, looked up anew for every question: a release
    or a login that was taken away counts at once."""

    tenant_id: uuid.UUID
    #: By source, what may be seen of it without asking the system: these areas
    #: (`<system_key>:<area>`), and of them these kinds of record.
    entries: Mapping[uuid.UUID, frozenset[str]] = field(default_factory=dict)
    kinds: Mapping[uuid.UUID, frozenset[str]] = field(default_factory=dict)
    #: By source, where the asker's own login leads to the place its records are from.
    own: Mapping[uuid.UUID, Own] = field(default_factory=dict)
    member_id: uuid.UUID | None = None
    #: The person asks themselves, or through their Oscar, and the question may use what
    #: is their own: nothing else gets what is theirs alone (`world.own`).
    themselves: bool = False
    #: What a run may have read whose work the asker may hear of.
    marks: frozenset[str] = frozenset()
    #: What the records it opens can be to oc8, whether or not there are any.
    shows: frozenset[str] = frozenset()
    #: Those of them that are open or closed. Also of a system that is not read just now.
    can_be_open: frozenset[str] = frozenset()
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
    #: By source, the words and links its records are shown with (`world.looks.looked`).
    looks: dict[uuid.UUID, Look] = field(default_factory=dict)

    def names_agents_of(self, department_id: uuid.UUID | None) -> bool:
        if self.scope is not None:
            return self.scope.may_view(department_id)
        return department_id is not None and department_id == self.department_id

    def opens(self, ref: m.WorldRef) -> bool:
        """Whether a release shows the area and kind the reference is of."""
        kinds = self.kinds.get(ref.source_id, ())
        return ref.entity in kinds and ref.entry in self.entries[ref.source_id]

    @property
    def by_own_login(self) -> bool:
        """The asker's own login decides what is shown, so that not everything there is
        may be. Said of every answer to them alike: it tells nothing."""
        return bool(self.own)

    @property
    def own_marks(self) -> frozenset[str]:
        """What an answer the asker's own login decided is marked with."""
        return frozenset(self.own_mark(source_id) for source_id in self.own)

    def own_mark(self, source_id: uuid.UUID) -> str:
        return f"{self.own[source_id].source.system_key}:member:{self.member_id}"

    @property
    def refused(self) -> frozenset[uuid.UUID]:
        """The sources whose system does not take the asker's own login."""
        known = {source_id for source_id, own in self.own.items() if is_refused(own.login)}
        return frozenset(known | self.asking.refused)

    @property
    def silent(self) -> frozenset[str]:
        """The names of the systems that did not answer."""
        return frozenset(self.systems[source_id] for source_id in self.asking.silent)


# ------------------------------------------------------------- what is released


@dataclass(frozen=True)
class _System:
    """A source whose system could be asked live."""

    source: m.WorldSource
    conn: m.McpConnection
    integration: Integration
    world: WorldDecl
    areas: Mapping[str, str]

    def entry(self, entity: str) -> str:
        return f"{self.source.system_key}:{self.areas[entity]}"


@dataclass(frozen=True)
class _Opened:
    """What releases show."""

    #: Of a source a kind of record.
    kinds: frozenset[tuple[uuid.UUID, str]] = frozenset()
    #: The areas, whichever source has them: what a run may have read.
    marks: frozenset[str] = frozenset()

    def __or__(self, other: _Opened) -> _Opened:
        return _Opened(self.kinds | other.kinds, self.marks | other.marks)

    def __and__(self, other: _Opened) -> _Opened:
        return _Opened(self.kinds & other.kinds, self.marks & other.marks)


@dataclass(frozen=True)
class _Granted:
    opened: _Opened = _Opened()
    #: By the name of a system, the kinds the asker's own login may be used for.
    #: None: all of all.
    own: Mapping[str, frozenset[str]] | None = field(default_factory=dict)
    #: The person hears of what their own login read.
    themselves: bool = False


async def may_open_world(db: AsyncSession, run: m.AgentRun, member_id: uuid.UUID) -> bool:
    """Whether the member `run` works for has `world:view` now."""
    from oc8.authz.authority import authority_for_member
    from oc8.authz.off_request import role_to_read_with
    from oc8.authz.permissions import MEMBER_ROLE, VIEW, WORLD, perm
    from oc8.data_rights.releases import live_member

    member = await live_member(db, member_id)
    if member is None:
        return False
    # Without an assigned role the one they sign in with says it. No person has less than a
    # member.
    role = await role_to_read_with(db, run, member) or MEMBER_ROLE
    authority = await authority_for_member(db, member, token_role=role)
    return perm(WORLD, VIEW) in authority.tenant_wide


async def world_sight(
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent | None,
    own_login: bool,
    through_oscar: bool = False,
) -> WorldSight:
    """What `asker` sees, `agent` asking for them. Without a person it is what the
    agent's department has, or outside people are told by it.

    `own_login`: whether this question may use the person's own login. Yes where they
    ask themselves; for a run what `asker_with_own_login` says of it. `through_oscar`:
    whether a run's question may be for what is their own (`own.whose`).

    A system an administrator blocked (`connections.blocked`) is none of Oscar's: he has no
    record of it and nothing marked with it. Whoever else asks has them as before, but for
    what was read there on a person's own login."""
    from oc8.authz.scope import scope_for_member
    from oc8.connections.blocked import blocked_among, load_blocks

    tenant_id = await _tenant(db)
    await _plain_plans(db)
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
    rows = await db.execute(
        select(m.WorldSource, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == m.WorldSource.connection_id)
        .where(m.WorldSource.tenant_id == tenant_id)
        .order_by(m.WorldSource.id)
    )
    places: dict[uuid.UUID, tuple[str, str]] = {}
    names: dict[uuid.UUID, str] = {}
    live: list[_System] = []
    systems, sources = await systems_in_use(db, tenant_id), rows.tuples().all()
    closed = await blocked_among(
        db, tenant_id, {*systems, *(source.system_key for source, _ in sources)}
    )
    not_oscars = closed if agent is not None and agent.is_tenant_assistant else frozenset()
    for source, conn in sources:
        places[source.id], names[source.id] = (source.system_key, source.target), conn.name
        if source.system_key in not_oscars:
            continue
        if (system := await _live(db, source, conn)) is not None:
            live.append(system)
    releases = _Releases(db, tenant_id, systems, live)
    granted = await _granted(releases, asker, member, agent, department)
    entries: dict[uuid.UUID, frozenset[str]] = {}
    shown: dict[uuid.UUID, frozenset[str]] = {}
    own: dict[uuid.UUID, Own] = {}
    shows: set[str] = set()
    can_be_open: set[str] = set()
    blocks = await load_blocks(db, tenant_id) if member is not None and own_login else None
    for system in live:
        key = system.source.id
        shown[key] = frozenset(entity for of, entity in granted.opened.kinds if of == key)
        entries[key] = frozenset(system.entry(entity) for entity in shown[key])
        if member is not None and own_login:
            may = frozenset(system.world.entities)
            if granted.own is not None:
                may &= granted.own.get(system.conn.name, frozenset())
            kinds = tuple(sorted(may - shown[key]))
            if kinds and (login := await _own_login(db, system, member.id, blocks)) is not None:
                own[key] = Own(system.source, login, system.world, kinds)
        opened = (*shown[key], *(own[key].kinds if key in own else ()))
        for decl in (system.world.entities[entity] for entity in opened):
            shows |= decl.kinds
            if decl.open_when is not None:
                can_be_open |= decl.kinds
    inside = member is not None or asker.kind == "automatic"
    marks = {mark for mark in granted.opened.marks if system_in(mark) not in not_oscars}
    if inside:
        marks |= {OUTSIDE_WORDS, COLLEAGUES}
    if member is not None and granted.themselves and own_login:
        marks |= {f"{key}:member:{member.id}" for key in releases.systems.keys() - closed}
    themselves = agent is None or agent.is_tenant_assistant
    if member is not None and themselves:
        # Of no system, so always.
        marks.add(OWN_MARK(member.id))
    return WorldSight(
        tenant_id,
        entries=entries,
        kinds=shown,
        own=own,
        member_id=member.id if member is not None else None,
        themselves=member is not None
        and own_login
        and themselves
        and (agent is None or through_oscar),
        marks=frozenset(marks),
        shows=frozenset(shows),
        can_be_open=frozenset(can_be_open),
        places=places,
        systems=names,
        inside=inside,
        scope=await scope_for_member(db, member) if member is not None else None,
        department_id=department.id if inside and department is not None else None,
    )


async def _plain_plans(db: AsyncSession) -> None:
    """For this transaction. The conditions here look dear to the planner and are not:
    compiling them takes longer than most of these queries. Not `jit = off`: see
    `backup.archive`."""
    await db.execute(select(func.set_config("jit_above_cost", "-1", True)))


async def _live(db: AsyncSession, source: m.WorldSource, conn: m.McpConnection) -> _System | None:
    """None: its capa is disabled or gone, and every call would fail."""
    from oc8.connections.integrations import integration_enabled, integration_of_row

    found, integration = mapped(conn), integration_of_row(conn)
    if found is None or integration is None or not await integration_enabled(db, integration):
        return None
    declared, world = found
    return _System(source, conn, integration, world, declared.data_areas)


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
    releases: _Releases,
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
    agent itself for; and never more than the agent could read by a call. Oscar and
    one's own agent have exactly the rights of the person they work for."""
    db = releases.db
    theirs = await team_departments(db, member) if member is not None else frozenset()
    if agent is None or department is None or (member is not None and agent.is_tenant_assistant):
        return _Granted(await releases.to(theirs), own=None, themselves=True)
    reach = await releases.reach(agent, department)
    if department.kind == DEPARTMENT_KIND_PERSONAL:
        return _Granted(await releases.to(theirs, reach), own=reach.kinds, themselves=True)
    if member is None and not (asker.outside or asker.kind == "automatic"):
        return _Granted()
    own_team = department.kind == DEPARTMENT_KIND_STANDARD
    of_agent = await releases.to(frozenset({department.id} if own_team else ()), reach)
    if asker.kind == "automatic":
        return _Granted(of_agent)
    told = await releases.through(agent, reach, None if member is None else theirs)
    if member is None:
        return _Granted(told)
    return _Granted(told | (await releases.to(theirs, reach) & of_agent), own=reach.kinds)


@dataclass(frozen=True)
class _Reach:
    """What an agent could read by a call that asks nobody."""

    #: By the name of a system, the kinds of record, with whatever login.
    kinds: Mapping[str, frozenset[str]] = field(default_factory=dict)
    #: Of these systems, where the organisation's login it would use leads.
    places: Mapping[str, tuple[str, str]] = field(default_factory=dict)


class _Releases:
    """What is released, by the places the logins behind the releases lead to."""

    def __init__(
        self,
        db: AsyncSession,
        tenant_id: uuid.UUID,
        systems: Mapping[str, list[m.McpConnection]],
        live: Sequence[_System],
    ) -> None:
        self.db, self.tenant_id, self.systems, self.live = db, tenant_id, systems, live
        self.names = frozenset(conn.name for conns in systems.values() for conn in conns)
        self._shared: frozenset[str] | None = None

    async def shared(self) -> frozenset[str]:
        """The names that several systems have: a release of one is of neither."""
        if self._shared is None:
            self._shared = await shared_names(self.db, self.tenant_id, self.names)
        return self._shared

    async def to(self, departments: frozenset[uuid.UUID], reach: _Reach | None = None) -> _Opened:
        """What the departments have. Each release counts for the place its department
        works in; through an agent (`reach`) for the one the agent does, as with its
        calls."""
        opened = _Opened()
        of_teams = await areas_by_department(
            self.db, tenant_id=self.tenant_id, department_ids=departments
        )
        for (department_id, name), areas in of_teams.items():
            entries = await self._entries(name, Released(to_departments=areas))
            if reach is not None:
                opened |= self._through(reach, name, entries)
            elif entries:
                place = await self._place_for(department_id, name)
                opened |= _Opened(self._at(place, entries), entries)
        return opened

    async def through(
        self, agent: m.Agent, reach: _Reach, departments: frozenset[uuid.UUID] | None
    ) -> _Opened:
        """What the agent is released to tell these departments, or (None) outside
        people."""
        opened = _Opened()
        released = await areas_through_agents(
            self.db, tenant_id=self.tenant_id, agent_ids=[agent.id], department_ids=departments
        )
        for (_, name), areas in released.items():
            if name in reach.kinds:
                entries = await self._entries(name, Released(through_agent=areas))
                opened |= self._through(reach, name, entries)
        return opened

    def _through(self, reach: _Reach, name: str, entries: frozenset[str]) -> _Opened:
        at = self._at(reach.places.get(name), entries)
        kinds = reach.kinds.get(name, frozenset())
        return _Opened(frozenset(of for of in at if of[1] in kinds), entries)

    async def _entries(self, name: str, released: Released) -> frozenset[str]:
        """The entries that are released under a name."""
        if name in await self.shared():
            return frozenset()
        entries: set[str] = set()
        for key, conns in self.systems.items():
            for conn in conns:
                if conn.name != name:
                    continue
                areas = [a for a in declared_areas(conn) if released.covers(frozenset({a}))]
                areas += [UNPLACED] if released.covers(None) else []
                entries |= {f"{key}:{area}" for area in areas}
        return frozenset(entries)

    def _at(
        self, place: tuple[str, str] | None, entries: Collection[str]
    ) -> frozenset[tuple[uuid.UUID, str]]:
        """The kinds of these areas in every source of the place."""
        return frozenset(
            (system.source.id, entity)
            for system in self.live
            if (system.source.system_key, system.source.target) == place
            for entity in system.world.entities
            if system.entry(entity) in entries
        )

    async def _place_for(self, department_id: uuid.UUID, name: str) -> tuple[str, str] | None:
        """Where the department works with the system: where the login leads that it
        would use, or if it has several, the one place all of them do; if it has none,
        the one all of the organisation's do. None: nobody can tell."""
        from oc8.connections.access import ConnectionRequired
        from oc8.connections.integrations import integration_of_row
        from oc8.connections.login import resolve_login
        from oc8.connections.tool_connection import tool_connections

        # Not any row of the name: the one its calls would go through.
        found = await tool_connections(
            self.db, names=[name], department_id=department_id, connected_only=False
        )
        if not found or system_key(found[0]) not in {s.source.system_key for s in self.live}:
            return None
        [conn] = found
        if (integration := integration_of_row(conn)) is None:
            return None
        try:
            choice = await resolve_login(
                self.db,
                agent=None,
                integration=integration,
                conn=conn,
                live_member_id=None,
                department_ids=[department_id],
                right="read",
            )
        except ConnectionRequired:
            if places := await self._places_of_its_own(conn, integration, department_id):
                return places.pop() if len(places) == 1 else None
            return await self._place_of_all(conn, integration)
        return await self._leads(conn, choice.oauth_connection or choice.credential)

    async def _places_of_its_own(
        self, conn: m.McpConnection, integration: Integration, department_id: uuid.UUID
    ) -> set[tuple[str, str] | None]:
        """Where the logins lead that are enabled for this very department."""
        if integration.credential_type is None:
            return set()
        login, enabled = m.Credential, m.CredentialDepartment
        logins = await self.db.scalars(
            select(login)
            .join(enabled, enabled.credential_id == login.id)
            .where(enabled.department_id == department_id, login.owner_member_id.is_(None))
            .where(login.credential_type == integration.credential_type)
        )
        return {await self._leads(conn, one) for one in logins}

    async def _place_of_all(
        self, conn: m.McpConnection, integration: Integration
    ) -> tuple[str, str] | None:
        """Where every login of the organisation leads that a department uses with the
        connection: enabled for it, or kept in a row of the name."""
        from oc8.connections.login import holds_copied_login
        from oc8.connections.tool_connection import not_retired
        from oc8.credentials.enablement import credentials_in_use

        places: set[tuple[str, str] | None] = set()
        if integration.credential_type is not None:
            for login in await credentials_in_use(
                self.db, integration.credential_type, archived_too=False
            ):
                places.add(await self._leads(conn, login))
        row, department = m.McpConnection, m.Department
        archived = select(department.id).where(department.deleted_at.is_not(None))
        named = select(row).where(row.tenant_id == self.tenant_id, row.name == conn.name)
        named = named.where(or_(row.department_id.is_(None), row.department_id.not_in(archived)))
        for other in await self.db.scalars(named.where(not_retired())):
            if _bound_to(other) != (None, None) or holds_copied_login(other, integration):
                try:
                    places.add(await self._bound_leads(other))
                except SourceRefused as exc:
                    if exc.code != "personal_login":
                        return None
        return places.pop() if len(places) == 1 else None

    async def _leads(self, conn: m.McpConnection, login: Login | None) -> tuple[str, str] | None:
        """Where a login of the organisation leads, or (None) the one the connection is
        bound to. Somebody's own is not one: it would show what they see."""
        if login is None:
            try:
                return await self._bound_leads(conn)
            except SourceRefused:
                return None
        if login.owner_member_id is not None:
            return None
        return system_key(conn), place_of(conn, login)

    async def _bound_leads(self, conn: m.McpConnection) -> tuple[str, str]:
        credential_id, oauth_connection_id = _bound_to(conn)
        login = await organisation_login(
            self.db, conn, credential_id=credential_id, oauth_connection_id=oauth_connection_id
        )
        return system_key(conn), place_of(conn, login)

    async def reach(self, agent: m.Agent, department: m.Department) -> _Reach:
        """By the steps of a run: what its department and its own settings switch on,
        its rules and the login it would use without a person's own. What a rule wants
        a person asked about is closed: nobody can be, for the map."""
        from oc8.agents.versioning import resolve_version
        from oc8.connections.access import (
            ConnectionRequired,
            live_chat,
            resolve_tool_access,
        )
        from oc8.connections.usable import agent_connections
        from oc8.data_rights.asker import UNIDENTIFIED
        from oc8.guardrails.runtime import load_guardrail_context, threshold_of

        conns = await agent_connections(self.db, agent, names=self.names)
        if not conns:
            return _Reach()
        payload = await resolve_version(self.db, None, agent)
        rules = await load_guardrail_context(
            self.db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            payload=payload,
            frame=department.frame or {},
            agent_threshold_eur=threshold_of(payload.get("presentation")),
        )
        kinds: dict[str, frozenset[str]] = {}
        places: dict[str, tuple[str, str]] = {}
        for conn in conns:
            if not (may := _may_read(rules, conn)):
                continue
            kinds[conn.name] = may
            run = live_chat(agent, None)
            try:
                access = await resolve_tool_access(
                    self.db, run=run, agent=agent, conn=conn, asker=UNIDENTIFIED
                )
            except (ConnectionRequired, PermissionError):
                continue
            place = await self._leads(conn, access.oauth_connection or access.credential)
            if place is not None:
                places[conn.name] = place
        return _Reach(kinds, places)


def _bound_to(conn: m.McpConnection) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The login or sign-in the connection itself names."""
    config = conn.config if isinstance(conn.config, dict) else {}
    return conn.credential_id, uuid_or_none(config.get("oauth_connection_id"))


def _may_read(rules: GuardrailContext, conn: m.McpConnection) -> frozenset[str]:
    """The kinds of record the agent may list, each judged as the call that does."""
    from oc8.agent.harness.stages.b_risk_tier import classify_tier
    from oc8.agent.mcp_auth import mcp_auth
    from oc8.authz.pdp import Effect, required_right
    from oc8.guardrails.lookup import read_decision

    if (found := mapped(conn)) is None:
        return frozenset()
    world, auth = found[1], mcp_auth(conn)
    tier = classify_tier(
        world.list_tool,
        scopes=auth.tool_scopes,
        config=conn.config or {},
        annotations=None,
        arguments={},
        core=False,
    )
    if tier != "read" or required_right(world.list_tool, auth.tool_scopes) != "read":
        return frozenset()
    # What a rule on the tool itself asks for it has, and this call leaves it out.
    asked = {
        condition.field.path.partition(".")[0]
        for rule in rules.rules.rules
        if (rule.scope.connection, rule.scope.tool) == (conn.name, world.list_tool)
        for condition in rule.conditions
        if condition.field.path
    }
    may = set()
    for entity, decl in world.entities.items():
        arguments = world.page.arguments(
            entity,
            fields=["id", *decl.fields],
            where=decl.leave_out,
            order="id",
            limit=world.page.size,
        )
        arguments |= world.page.fixed
        decision = read_decision(
            rules,
            connection=conn.name,
            read_tool=world.list_tool,
            config=conn.config or {},
            arguments=arguments,
            # Nothing else is known of the tool: a rule about the amounts of the system
            # is not about a list.
            input_schema={"properties": {name: {} for name in asked | arguments.keys()}},
            value_spec=auth.value_spec,
            attribute_specs=auth.guardrail_attribute_specs,
        )
        if decision.effect is Effect.ALLOW:
            may.add(entity)
    return frozenset(may)


async def departments_shown(
    db: AsyncSession, conn: m.McpConnection, login: Login, departments: Iterable[uuid.UUID]
) -> dict[str, set[uuid.UUID]]:
    """By area, those of `departments` that would see what the map read of it through
    `conn` with `login`."""
    source = m.WorldSource(
        id=uuid.uuid4(),
        tenant_id=conn.tenant_id,
        connection_id=conn.id,
        system_key=system_key(conn),
        target=place_of(conn, login),
    )
    found: dict[str, set[uuid.UUID]] = defaultdict(set)
    if (system := await _live(db, source, conn)) is None:
        return found
    systems = await systems_in_use(db, conn.tenant_id)
    releases = _Releases(db, conn.tenant_id, systems, [system])
    for department_id in departments:
        for _, entity in (await releases.to(frozenset({department_id}))).kinds:
            found[system.areas[entity]].add(department_id)
    return found


@dataclass(frozen=True)
class Readers:
    """Who sees records of a kind without a login of their own."""

    departments: list[m.Department]
    #: An agent, whom it may tell: these departments, and whether outside people.
    agents: list[tuple[m.Agent, list[m.Department], bool]]


async def released_to(
    db: AsyncSession, kinds: Collection[tuple[uuid.UUID, str]]
) -> dict[tuple[uuid.UUID, str], Readers]:
    """To whom a release shows each of these: of a source a kind of record. Worked out as for
    the person who asks (`world_sight`), so that a release that leads elsewhere, or that the
    agent itself could not read, is none."""
    from oc8.data_rights.review import release_holders

    tenant_id = await _tenant(db)
    rows = await db.execute(
        select(m.WorldSource, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == m.WorldSource.connection_id)
        .where(one_of(m.WorldSource.id, {source_id for source_id, _ in kinds}))
    )
    live = [s for row in rows.tuples().all() if (s := await _live(db, *row)) is not None]
    systems = await systems_in_use(db, tenant_id)
    releases = _Releases(db, tenant_id, systems, live)
    keys = {system.source.system_key for system in live}
    names = sorted({conn.name for key in keys for conn in systems.get(key, ())})
    departments: dict[m.Department, frozenset[tuple[uuid.UUID, str]]] = {}
    agents: dict[m.Agent, tuple[dict[m.Department, None], bool]] = {}
    for name in names:
        holders = await release_holders(db, tenant_id, name)
        for department, _ in holders.departments:
            if department.kind == DEPARTMENT_KIND_STANDARD and department not in departments:
                departments[department] = (await releases.to(frozenset({department.id}))).kinds
        for agent, _, teams, outside in holders.agents:
            before, beside = agents.get(agent, ({}, False))
            # None is released to a personal department; a row of old may still say so.
            shared = [team for team in teams if team.kind == DEPARTMENT_KIND_STANDARD]
            agents[agent] = (before | dict.fromkeys(shared), beside or outside)
    #: By agent, whom it may tell of which kinds; None: outside people.
    told: dict[m.Agent, dict[m.Department | None, frozenset[tuple[uuid.UUID, str]]]] = {}
    for agent, (teams_of, outside) in agents.items():
        if (found := await _agent(db, agent.id)) is None:
            continue
        reach, told[agent] = await releases.reach(*found), {}
        for team in [*teams_of, *([None] if outside else [])]:
            whom = frozenset({team.id}) if team is not None else None
            told[agent][team] = (await releases.through(agent, reach, whom)).kinds
    shown: dict[tuple[uuid.UUID, str], Readers] = {}
    for kind in kinds:
        by_agent = []
        for agent in sorted(told, key=_by_name):
            if to := [team for team, opened in told[agent].items() if kind in opened]:
                teams_told = sorted((team for team in to if team is not None), key=_by_name)
                by_agent.append((agent, teams_told, None in to))
        of_teams = [team for team, opened in departments.items() if kind in opened]
        shown[kind] = Readers(sorted(of_teams, key=_by_name), by_agent)
    return shown


def _by_name(row: m.Department | m.Agent) -> tuple[str, uuid.UUID]:
    return row.name.lower(), row.id


async def _own_login(
    db: AsyncSession, system: _System, member_id: uuid.UUID, blocks: Blocks | None
) -> Login | None:
    """The person's own login, if it leads to where the source's records are from:
    the same id means another record in another database."""
    from oc8.connections.login import own_login

    choice = await own_login(db, system.integration, member_id, blocks=blocks)
    login = choice and (choice.credential or choice.oauth_connection)
    return login if login and leads_to(system.conn, login, system.source) else None


# ------------------------------------------------------------ which records are


def _opened(sight: WorldSight, ref: Any, *, looked_up: bool = False) -> ColumnElement[bool]:
    """A release shows the area of the queried reference. `looked_up`: see `visible`."""
    every = {entry for entries in sight.entries.values() for entry in entries}
    of_it = [
        and_(
            ref.source_id == source_id,
            one_of(ref.entry, sorted(entries)),
            one_of(ref.entity, sorted(sight.kinds[source_id])),
        )
        for source_id, entries in sight.entries.items()
        if entries
    ]
    # The first says nothing more: an index begins with it.
    opened = and_(one_of(ref.entry, sorted(every)), or_(false(), *of_it))
    # No index is looked for inside of an `IS TRUE`.
    return and_(ref.tenant_id == sight.tenant_id, opened.is_(True) if looked_up else opened)


def visible(
    sight: WorldSight, ref: Any = m.WorldRef, *, looked_up: bool = True
) -> ColumnElement[bool]:
    """The queried reference may be seen without asking its system. A private person
    is on the map only because another record names them, so only who sees such a
    record sees them: they would tell of it.

    `looked_up`: the references are found by their ids, and this only sorts out. The
    database takes an organisation or a system its statistics do not know for empty: it
    would read all there is of an area for each id."""
    opened = _opened(sight, ref, looked_up=looked_up)
    return and_(opened, or_(not_(ref.only_when_named), _named(sight, ref)))


def askable(sight: WorldSight, ref: Any = m.WorldRef) -> ColumnElement[bool]:
    """The queried reference may be seen, or the person's login has to say
    (`confirmed`). Nothing of such a row may get out before."""
    if not sight.own:
        return visible(sight, ref)
    of_it = [
        and_(ref.source_id == source_id, one_of(ref.entity, own.kinds))
        for source_id, own in sight.own.items()
    ]
    # Of these the login may show who names them.
    of_it.append(and_(ref.only_when_named, one_of(ref.source_id, sight.own), _opened(sight, ref)))
    return and_(ref.tenant_id == sight.tenant_id, or_(visible(sight, ref), *of_it).is_(True))


def _named(sight: WorldSight, ref: Any) -> ColumnElement[bool]:
    """A record that may be seen names the reference, or an address or employee of it
    that may be seen too. As `_find_named`."""

    def by_another(named: Any) -> ColumnElement[bool]:
        link, namer = aliased(m.WorldLink), aliased(m.WorldRef)
        joined = select(link.id).join(namer, namer.id == link.from_ref_id)
        return joined.exists().where(
            link.to_ref_id == named,
            link.kind.not_in(WITHIN_A_THING),
            not_(namer.only_when_named),
            _opened(sight, namer, looked_up=True),
        )

    part, middle = aliased(m.WorldLink), aliased(m.WorldRef)
    # A join in words: inside a lateral part SQLAlchemy takes one in the filter for none
    # and warns of a cartesian product.
    joined = select(part.id).join(middle, middle.id == part.from_ref_id)
    through = joined.exists().where(
        part.to_ref_id == ref.id,
        part.kind.in_(WITHIN_A_THING),
        _opened(sight, middle, looked_up=True),
        by_another(middle.id),
    )
    return or_(by_another(ref.id), through)


async def confirmed(
    db: AsyncSession,
    sight: WorldSight,
    refs: Sequence[m.WorldRef],
    *,
    passing: Collection[m.WorldRef] = (),
) -> list[SeenRef]:
    """Those of `refs` the asker may see, in their order, with what they may see of
    each. One step of a question: every system the person has a login to is asked, also
    about nothing. `passing`: those of `refs` that hang on private persons whom maybe nothing
    names. What is said of them is for this question only: a later one would tell by an
    answer that is older that they do. So is what is said of a person's addresses."""
    free = await released(db, sight, refs)
    if not sight.own:
        return [free[ref.id] for ref in refs if ref.id in free]
    rest = [ref for ref in refs if ref.id not in free and ref.source_id in sight.own]
    named = sight.asking.named
    persons = {ref.id: ref for ref in rest if ref.only_when_named and ref.id not in named}
    parts = await _parts_of(db, persons)
    ask_about = [ref for ref in [*rest, *(part for _, part in parts)] if not sight.opens(ref)]
    whose = [*persons.values(), *(part for _, part in parts)]
    for_now = {_name(ref) for ref in passing}
    for_now |= {_name(part) for _, part in parts} - {_name(ref) for ref in rest}
    told = await _ask(db, sight, ask_about, whose, for_now)
    found = await _find_named(db, sight, persons, parts, told)
    named |= {id_: id_ in found for id_ in persons}
    return _known(sight, refs, free)[0]


async def known(
    db: AsyncSession, sight: WorldSight, refs: Sequence[m.WorldRef]
) -> tuple[list[SeenRef], list[m.WorldRef]]:
    """Without asking: those of `refs` the asker may see, and those that only
    `confirmed` can tell of."""
    return _known(sight, refs, await released(db, sight, refs))


def _known(
    sight: WorldSight, refs: Sequence[m.WorldRef], free: Mapping[uuid.UUID, SeenRef]
) -> tuple[list[SeenRef], list[m.WorldRef]]:
    seen, open_ = [], []
    for ref in refs:
        if ref.id in free:
            seen.append(free[ref.id])
        elif ref.source_id not in sight.own:
            continue
        elif ref.only_when_named and ref.id not in sight.asking.named:
            open_.append(ref)
        elif not sight.opens(ref) and _name(ref) not in sight.asking.said:
            open_.append(ref)
        elif not ref.only_when_named or sight.asking.named[ref.id]:
            if (one := as_told(sight, ref)) is not None:
                seen.append(one)
    return seen, open_


async def released(
    db: AsyncSession, sight: WorldSight, refs: Collection[m.WorldRef]
) -> dict[uuid.UUID, SeenRef]:
    """Those of `refs` that may be seen without asking their system."""
    ids = {ref.id for ref in refs}
    free = set(
        await db.scalars(select(m.WorldRef.id).where(one_of(m.WorldRef.id, ids), visible(sight)))
    )
    return {ref.id: _whole(ref, ref.entry) for ref in refs if ref.id in free}


def _told(sight: WorldSight, ref: m.WorldRef) -> _Told:
    if sight.opens(ref):
        return "whole"
    return sight.asking.said.get(_name(ref), "nothing")


def _name(ref: m.WorldRef) -> _Name:
    return ref.source_id, ref.entity, ref.record_id


def as_told(sight: WorldSight, ref: m.WorldRef) -> SeenRef | None:
    """What a release or the login shows of it. Of a private person that says nothing
    yet: see `visible`."""
    told = _told(sight, ref)
    if told == "nothing":
        return None
    mark = ref.entry if sight.opens(ref) else sight.own_mark(ref.source_id)
    if told == "whole":
        return _whole(ref, mark)
    if told == "bare":
        return SeenRef(**_which(ref), mark=mark, bare=True)
    decl = sight.own[ref.source_id].world.entities[ref.entity]
    stored = {"status": ref.status, "due_on": ref.due_on, "is_open": ref.is_open}
    kept = decl.without_optional(
        {**stored, "archived": ref.archived, "facts": ref.facts, "roles": ref.roles}
    )
    return SeenRef(
        **_which(ref),
        **kept,
        mark=mark,
        created_there=ref.created_there,
        lacks=frozenset(decl.optional),
        closed_keys=decl.optional_keys,
    )


def _which(ref: m.WorldRef) -> dict[str, Any]:
    same = ("id", "source_id", "entity", "record_id", "kind", "name", "changed_there")
    return {name: getattr(ref, name) for name in same}


def _whole(ref: m.WorldRef, mark: str) -> SeenRef:
    told = ("status", "is_open", "archived", "due_on", "created_there", "facts", "roles")
    return SeenRef(**_which(ref), mark=mark, **{name: getattr(ref, name) for name in told})


# ------------------------------------------------- what the systems name themselves


async def naming(
    db: AsyncSession, sight: WorldSight, refs: Collection[SeenRef], *, most: int | None = None
) -> set[uuid.UUID]:
    """The newest records that name one of `refs`, a page of each kind or `most`, as the
    systems show them to the person's own login. Like all below only such as are on the
    map, and one step as `confirmed`: every system is asked about every kind."""
    return (await _theirs(db, sight, _naming(sight, refs, most)))[0]


@dataclass(frozen=True)
class AllNaming:
    """What the systems name that names a thing."""

    ids: set[uuid.UUID]
    #: The kinds of which there may be more, and whether there may be more open ones.
    more: frozenset[str]
    more_open: bool


async def all_naming(
    db: AsyncSession,
    sight: WorldSight,
    refs: Collection[SeenRef],
    *,
    kinds: Collection[str] | None = None,
    most: int | None = None,
) -> AllNaming:
    """As `naming`, and of a kind of which there are more than a page or `most` the newest
    open ones too: these may be older. Only that takes one more step. `kinds`: only what may
    be one of these. They must not hang on anything that may be hidden."""
    questions = _naming(sight, refs, most, kinds)
    answers = await _told_by(db, sight, questions)
    ids, _ = await _listed(db, sight, zip(questions, answers, strict=True))
    full = [one for one, shown in zip(questions, answers, strict=True) if shown and shown.more]
    more: set[str] = set()
    of_open: list[Question] = []
    for one in full:
        decl = sight.own[one.source.id].world.entities[one.entity]
        more |= decl.kinds
        if decl.open_when is not None:
            is_open = [[list(test)] for test in decl.open_when]
            tests = [all_of([pointing, *is_open]) for pointing in one.any_of]
            of_open.append(replace(one, any_of=tests, exact=True))
    if not of_open:
        return AllNaming(ids, frozenset(more), False)
    opened, more_open = await _theirs(db, sight, of_open)
    return AllNaming(ids | opened, frozenset(more), more_open)


def _naming(
    sight: WorldSight,
    refs: Collection[SeenRef],
    most: int | None = None,
    kinds: Collection[str] | None = None,
) -> list[Question]:
    questions = []
    for own in sight.own.values():
        for entity in own.kinds:
            if kinds is not None and not own.world.entities[entity].kinds & set(kinds):
                continue
            pointing = _pointing_at(sight, own, entity, refs)
            if pointing and (own.source.id, entity) not in sight.asking.closed:
                questions.append(_newest_of(own, entity, pointing, most))
    return questions


async def parts_shown(
    db: AsyncSession, sight: WorldSight, of: SeenRef, *, most: int
) -> tuple[set[uuid.UUID], bool]:
    """The newest addresses and people of a visible record, as its system shows them to
    the person's own login, and whether it shows more than these."""
    own = sight.own.get(of.source_id)
    if own is None or of.entity not in own.kinds:
        return set(), False
    there = _pointing_at(sight, own, of.entity, [of], parts_only=True)
    if not there or (of.source_id, of.entity) in sight.asking.closed:
        return set(), False
    return await _theirs(db, sight, [_newest_of(own, of.entity, there, most)])


async def searched(
    db: AsyncSession,
    sight: WorldSight,
    words: Sequence[str],
    keys: Sequence[tuple[str, Sequence[str]]],
    kinds: Collection[str],
    *,
    open_only: bool = False,
) -> tuple[set[uuid.UUID], bool]:
    """The newest records of the person's own whose name holds all `words`, or that have
    one of `keys` (a rule, and how it may be written), and whether there are more. A
    login that may not read a key still finds the names (`Question.where`). `open_only`:
    as for `newest`."""
    questions = []
    for own in sight.own.values():
        contains = own.world.page.contains
        for entity in own.kinds if contains else ():
            decl = own.world.entities[entity]
            if kinds and decl.kinds.isdisjoint(kinds):
                continue
            tests: list[Sequence[Any]] = [decl.named(words, contains)] if words else []
            for rule, written in keys:
                if (name := decl.keys.get(typing.cast(Any, rule))) is not None:
                    tests += [[[name, contains, one]] for one in written]
            if open_only:
                if decl.open_when is None:
                    continue
                is_open = [[list(test)] for test in decl.open_when]
                tests = [all_of([one, *is_open]) for one in tests]
            questions.append(replace(_newest_of(own, entity, tests or [NOTHING]), exact=open_only))
    return await _theirs(db, sight, questions)


def tells_open(sight: WorldSight, ref: SeenRef) -> bool:
    """Whether the asker may know if it is open, wherever that can be said of its kind."""
    own = sight.own.get(ref.source_id)
    if own is None or ref.entity not in own.world.entities:
        return True
    fields = own.world.entities[ref.entity].open_fields
    return not fields or not (ref.bare or fields & ref.lacks)


async def newest(
    db: AsyncSession,
    sight: WorldSight,
    since: dt.datetime,
    kinds: Collection[str],
    *,
    open_only: bool = False,
) -> tuple[set[uuid.UUID], bool]:
    """The records of the person's own changed last, none before `since`, and whether
    there are more. `open_only`: where a login may not read what says so, there may be."""
    questions = []
    since = max(since, dt.datetime(1970, 1, 1, tzinfo=dt.UTC)).astimezone(dt.UTC)
    for own in sight.own.values():
        for entity in own.kinds:
            decl = own.world.entities[entity]
            if kinds and decl.kinds.isdisjoint(kinds):
                continue
            if open_only and decl.open_when is None:
                continue
            after = [decl.changed, ">=", since.strftime(own.world.page.time_format)]
            always = [after, *(map(list, decl.open_when or ()) if open_only else ())]
            # Else the records of another kind would take the places on the page.
            of_kinds = [one for kind in sorted(set(kinds)) for one in decl.filters_for(kind)]
            tests = [all_of([[test] for test in (*always, *one)]) for one in of_kinds or [[]]]
            questions.append(replace(_newest_of(own, entity, tests), exact=open_only))
    return await _theirs(db, sight, questions)


async def with_keys(db: AsyncSession, sight: WorldSight, most: int) -> set[uuid.UUID]:
    """The newest records of the person's own that have something others may be the same
    by, `most` for each kind and rule."""
    questions = [
        _newest_of(own, entity, [[[name, "!=", False]]], most)
        for own in sight.own.values()
        for entity in own.kinds
        for name in own.world.entities[entity].keys.values()
    ]
    return (await _theirs(db, sight, questions))[0]


@dataclass(frozen=True)
class Near:
    """What the systems named beside some records."""

    ids: set[uuid.UUID]
    #: By the keys of `doubtful`; `cut`: there may be more, for want of room.
    beside: set[uuid.UUID]
    cut: bool


async def near(
    db: AsyncSession,
    sight: WorldSight,
    keys: Sequence[Key],
    parents: Collection[SeenRef],
    others: Collection[m.WorldRef],
    doubtful: Collection[Key] | None,
) -> Near:
    """The newest records of the person's own that have one of `keys`, or are a part of
    one of `parents`, and of `others` those that are theirs. One step and one question for
    each kind that has keys or parts, also for nothing. `doubtful`: the keys of private
    persons of whom nobody knows yet whether anything names them. They are asked apart, as
    they may take no place from the others; None: this question has no such persons. Of
    `keys` the first count, where there are too many (`_MOST_KEYS`)."""
    questions, apart = [], []
    asked: dict[tuple[uuid.UUID, str], list[str]] = {}
    for own in sight.own.values():
        for entity in own.kinds:
            decl = own.world.entities[entity]
            if not decl.keys and decl.part_of is None:
                continue
            kind = own.source.id, entity
            these = [ref for ref in others if (ref.source_id, ref.entity) == kind]
            asked[kind] = sorted(r.record_id for r in these if _name(r) not in sight.asking.said)
            any_of = [_these(own, asked[kind]), *_with(own, entity, keys)]
            if decl.part_of is not None:
                any_of += _pointing_at(sight, own, entity, parents, parts_only=True)
            questions.append(_newest_of(own, entity, any_of, MOST_ASKED))
            if doubtful is not None:
                any_of = _with(own, entity, sorted(doubtful)) or [NOTHING]
                apart.append(_newest_of(own, entity, any_of, MOST_ASKED))
    answers = await _answers(db, sight, [*questions, *apart])
    theirs, _ = await _listed(db, sight, zip(questions, answers, strict=False), asked=asked)
    some = [*zip(apart, answers[len(questions) :], strict=True)]
    # Not kept: what somebody has who may be hidden brought it.
    beside, more = await _listed(db, sight, some, keep=False)
    many = any(len({v for of, v in doubtful or () if of == rule}) > _MOST_KEYS for rule in RULES)
    return Near(theirs, beside, more or many or any(shown is None for _, shown in some))


def _with(own: Own, entity: str, keys: Sequence[Key]) -> list[Sequence[Any]]:
    """The filters for the records of a kind that have one of `keys`."""
    contains = own.world.page.contains
    tests: list[Sequence[Any]] = []
    for rule, name in own.world.entities[entity].keys.items() if contains else ():
        values = [value for of, value in keys if of == rule][:_MOST_KEYS]
        tests += [[[name, contains, value]] for value in values]
    return tests


def _these(own: Own, ids: Collection[str]) -> list[Any]:
    return [["id", "in", _filled_up(own, [as_id(id_) for id_ in ids])]]


async def persons_named(db: AsyncSession, sight: WorldSight) -> set[uuid.UUID]:
    """The private persons of released areas that the newest records of the person's own
    name, `MOST_ASKED` of each kind. Asked once in a question, and not where nobody is
    released only by half."""
    asking = sight.asking
    half = any(
        own.world.entities[kind].only_when_linked
        for source_id, own in sight.own.items()
        for kind in sight.kinds[source_id]
    )
    if asking.persons is not None or not half:
        return asking.persons or set()
    questions = []
    for own in sight.own.values():
        for entity in own.kinds:
            if links := own.world.entities[entity].links:
                some = [[[link.field, "!=", False]] for link in links]
                questions.append(_newest_of(own, entity, some, MOST_ASKED))
    namers, _ = await _theirs(db, sight, questions, bare_too=False)
    link, ref, namer = m.WorldLink, m.WorldRef, aliased(m.WorldRef)
    named = (
        select(link.to_ref_id)
        .join(namer, namer.id == link.from_ref_id)
        .where(one_of(namer.id, namers), not_(namer.only_when_named))
        .where(link.kind.not_in(WITHIN_A_THING))
    )
    # What names an address or an employee of somebody, names them.
    part = aliased(ref)
    whose = (
        select(link.to_ref_id)
        .join(part, part.id == link.from_ref_id)
        .where(part.id.in_(named), link.kind.in_(WITHIN_A_THING))
        .where(_opened(sight, part, looked_up=True))
    )
    persons = select(ref.id).where(
        ref.only_when_named, _opened(sight, ref), or_(ref.id.in_(named), ref.id.in_(whose))
    )
    asking.persons = set(await db.scalars(persons))
    asking.named |= dict.fromkeys(asking.persons, True)
    return asking.persons


def _newest_of(
    own: Own, entity: str, any_of: Sequence[Sequence[Any]], most: int | None = None
) -> Question:
    order = f"{own.world.entities[entity].changed} desc,id desc"
    return Question(own.source, own.login, entity, any_of, order, most or own.world.page.size)


def _pointing_at(
    sight: WorldSight,
    own: Own,
    entity: str,
    refs: Iterable[m.WorldRef | SeenRef],
    *,
    parts_only: bool = False,
    parts_too: bool = True,
) -> list[Sequence[Any]]:
    """The filters for the records of a kind that name one of `refs`, or are a part of
    it. Of none they are about no record; none where the kind names nothing."""
    there: dict[str, list[int | str]] = defaultdict(list)
    for ref in refs:
        if sight.places[ref.source_id] == sight.places[own.source.id]:
            there[ref.entity].append(as_id(ref.record_id))
    decl = own.world.entities[entity]
    links = [] if parts_only else [link for link in decl.links if parts_too or link.names_another]
    pointing = {link.field: link.entity for link in links}
    if parts_too and decl.part_of is not None:
        pointing[decl.part_of.field] = decl.part_of.entity
    return [[[name, "in", _filled_up(own, there[to])]] for name, to in pointing.items()]


def _filled_up(own: Own, ids: Collection[int | str]) -> list[int | str]:
    """To a whole number of pages, with an id again: how long a list is would tell of
    hidden ones in it."""
    size = own.world.page.size
    many = max(1, -(-len(ids) // size)) * size
    last = [*ids][-1] if ids else as_id(NO_RECORD)
    return [*ids, *[last] * (many - len(ids))]


async def _theirs(
    db: AsyncSession, sight: WorldSight, questions: Sequence[Question], *, bare_too: bool = True
) -> tuple[set[uuid.UUID], bool]:
    """The references of what the systems answer, and whether there is more. `bare_too`:
    also those of which the login shows no more than which they are."""
    if not sight.own:
        return set(), False
    answers = await _told_by(db, sight, questions)
    return await _listed(db, sight, zip(questions, answers, strict=True), bare_too=bare_too)


async def _told_by(
    db: AsyncSession, sight: WorldSight, questions: Sequence[Question]
) -> list[Shown | None]:
    answers = await _answers(db, sight, questions)
    sight.asking.waiting |= {key for shown in answers if shown for key in shown.waiting}
    return answers


async def _listed(
    db: AsyncSession,
    sight: WorldSight,
    answers: Iterable[tuple[Question, Shown | None]],
    *,
    bare_too: bool = True,
    keep: bool = True,
    asked: Mapping[tuple[uuid.UUID, str], Sequence[str]] = MappingProxyType({}),
) -> tuple[set[uuid.UUID], bool]:
    """As `_theirs`. `keep`: remember that they are the person's; and of the ids `asked`
    of a kind, which are not."""
    said: dict[_Name, _Told] = {}
    listed: set[_Name] = set()
    more = False
    for question, shown in answers:
        if shown is None:
            continue
        kind = question.source.id, question.entity
        if shown.complete and not shown.more:
            for id_ in asked.get(kind, ()):
                said.setdefault((*kind, id_), "nothing")
        if shown.level is None:
            continue
        level: _Told = shown.level
        for id_ in shown.ids:
            # Two questions about one kind may be answered with more and with less.
            if _TOLD.index(level) < _TOLD.index(said.get((*kind, id_), "nothing")):
                said[*kind, id_] = level
        if bare_too or level != "bare":
            listed |= {(*kind, id_) for id_ in shown.ids}
        more = more or shown.more or not shown.complete
    if keep:
        sight.asking.said |= said
        await _keep(sight, said)
    return set(await db.scalars(select(m.WorldRef.id).where(_is_one_of(listed)))), more


def _is_one_of(names: Collection[_Name]) -> ColumnElement[bool]:
    # A list for each part: a tuple would send a parameter for every value.
    ref = m.WorldRef
    parts = [[str(name[n]) for name in names] for n in range(3)]
    columns = func.unnest(*(literal(part, ARRAY(Text)) for part in parts))
    listed = columns.table_valued("s", "e", "r").render_derived()
    return ref.id.in_(
        select(ref.id).join(
            listed,
            and_(
                ref.source_id == cast(listed.c.s, ref.source_id.type),
                ref.entity == listed.c.e,
                ref.record_id == listed.c.r,
            ),
        )
    )


# ----------------------------------------------------------- who names whom


async def _parts_of(
    db: AsyncSession, persons: Collection[uuid.UUID]
) -> list[tuple[uuid.UUID, m.WorldRef]]:
    """The addresses and employees of these: what names one of them, names the person."""
    link, part = m.WorldLink, m.WorldRef
    rows = await db.execute(
        select(link.to_ref_id, part)
        .join(part, part.id == link.from_ref_id)
        .where(one_of(link.to_ref_id, persons), link.kind.in_(WITHIN_A_THING))
    )
    return [(to, row) for to, row in rows.tuples() if to is not None]


async def _find_named(
    db: AsyncSession,
    sight: WorldSight,
    persons: Collection[uuid.UUID],
    parts: Sequence[tuple[uuid.UUID, m.WorldRef]],
    told: Collection[_Name],
) -> set[uuid.UUID]:
    """Which of `persons` something visible names: a record that a release shows, or one
    of `told`, themselves or a visible one of `parts`."""
    link, namer = m.WorldLink, m.WorldRef
    theirs = set(await db.scalars(select(namer.id).where(_is_one_of(told))))
    # A bare one does not tell whom it names.
    seen = [(of, part.id) for of, part in parts if _told(sight, part) in ("whole", "required")]
    rows = await db.scalars(
        select(link.to_ref_id)
        .join(namer, namer.id == link.from_ref_id)
        .where(one_of(link.to_ref_id, {*persons, *(id_ for _, id_ in seen)}))
        .where(link.kind.not_in(WITHIN_A_THING), not_(namer.only_when_named))
        .where(or_(_opened(sight, namer), one_of(namer.id, theirs)).is_(True))
        .distinct()
    )
    named = set(rows)
    return {id_ for id_ in persons if id_ in named} | {of for of, id_ in seen if id_ in named}


# --------------------------------------------------- asking with a person's login


async def _ask(
    db: AsyncSession,
    sight: WorldSight,
    refs: Iterable[m.WorldRef],
    whose: Collection[m.WorldRef],
    for_now: Collection[_Name] = (),
) -> list[_Name]:
    """Find out which of `refs` the systems show to the person's own login, and which
    records that name one of `whose` (returned: those that tell it). Asks about every
    kind of record that is not released, about no record where there is nothing to ask,
    and always the cache. Of `for_now` nothing is kept."""
    asking = sight.asking
    names = {_name(ref) for ref in refs} - asking.said.keys()
    names = {name for name in names if name[1] in sight.own[name[0]].kinds}
    asking.said |= await _kept(sight, names)
    waiting: dict[tuple[uuid.UUID, str], list[str]] = {
        (source_id, entity): []
        for source_id, own in sight.own.items()
        for entity in own.kinds
        if (source_id, entity) not in asking.closed
    }
    for source_id, entity, record_id in sorted(names - asking.said.keys()):
        if (source_id, entity) in waiting:
            waiting[source_id, entity].append(record_id)
    questions = []
    for (source_id, entity), ids in waiting.items():
        own = sight.own[source_id]
        # What is within a thing names nobody: its parts are among `refs`.
        naming_ = _pointing_at(sight, own, entity, whose, parts_too=False)
        any_of = [_these(own, ids), *naming_]
        questions.append(Question(own.source, own.login, entity, any_of, most=_MOST_TOLD))
    said = dict[_Name, _Told]()
    telling: list[_Name] = []
    for kind, shown in zip(waiting, await _answers(db, sight, questions), strict=True):
        if shown is None:
            continue
        if shown.level is None:
            told = {}
        else:
            told = {id_: shown.level for id_ in shown.ids}
            telling += [(*kind, id_) for id_ in told if shown.level != "bare"]
        # Of those after a page that did not come nothing is known.
        whole = shown.complete and not shown.more
        answered = [id_ for id_ in waiting[kind] if whole or id_ in told]
        # Only of those asked about: a hidden link may have brought the others.
        said.update({(*kind, id_): told.get(id_, "nothing") for id_ in answered})
    asking.said |= said
    await _keep(sight, {name: one for name, one in said.items() if name not in for_now})
    return telling


async def _answers(
    db: AsyncSession, sight: WorldSight, questions: Sequence[Question]
) -> list[Shown | None]:
    asking = sight.asking
    if asking.ends is None:
        await _open(db, sight)
        asking.ends = _no_later(time.monotonic() + (asking.within_s or WITHIN_S), asking)
    now = time.monotonic()
    left = max(asking.ends - now, 0)
    # One more than planned: what is found may lead further.
    until = now + min(left, max(left / (asking.steps + 1), _STEP_S))
    asking.steps = max(asking.steps - 1, 0)
    there = [n for n, q in enumerate(questions) if (q.source.id, q.entity) not in asking.closed]
    answers: list[Shown | None] = [None] * len(questions)
    refused: set[uuid.UUID] = set()
    before = _as_of(sight)
    found = await look(db, [questions[n] for n in there], deadline=until, refused=refused)
    await _note_refused(sight, refused, before)
    # It ended the transaction.
    await _plain_plans(db)
    for n, shown in zip(there, found, strict=True):
        answers[n] = shown
        kind = questions[n].source.id, questions[n].entity
        if shown is None or shown.level is None:
            asking.closed.add(kind)
        if shown is None or not shown.complete:
            asking.silent.add(kind[0])
    return answers


def _as_of(sight: WorldSight) -> dict[uuid.UUID, dt.datetime]:
    return {id_: own.login.updated_at for id_, own in sight.own.items()}


async def _note_refused(
    sight: WorldSight, found: Collection[uuid.UUID], before: Mapping[uuid.UUID, dt.datetime]
) -> None:
    if not sight.asking.spares_refused:
        return
    for source_id in found:
        sight.asking.refused.add(source_id)
        await note_refused(sight.own[source_id].login, before[source_id])


def _no_later(at: float, asking: _Asking) -> float:
    return at if asking.until is None else min(at, asking.until)


async def _open(db: AsyncSession, sight: WorldSight) -> None:
    """Once in a question, for all systems, whatever is asked: starting a bridge and
    signing in may take longer than the answers."""
    asking = sight.asking
    spared = sight.refused if asking.spares_refused else frozenset()
    logins = {
        id_: (own.source, own.login, own.kinds[0])
        for id_, own in sight.own.items()
        if id_ not in spared
    }
    until = _no_later(time.monotonic() + OPENS_WITHIN_S, asking)
    before = _as_of(sight)
    failed = await open_sessions(db, logins, deadline=until, checks_login=asking.spares_refused)
    refused = {id_ for id_, why in failed.items() if why == "login_refused"}
    await _note_refused(sight, refused, before)
    for source_id in {*spared, *failed}:
        asking.silent.add(source_id)
        asking.closed |= {(source_id, kind) for kind in sight.own[source_id].kinds}


def _key(sight: WorldSight, name: _Name) -> str:
    """With everything that says whose answer it is and to what: another login, an
    edited one, another place or other fields are asked anew."""
    source_id, entity, record_id = name
    own = sight.own[source_id]
    edited = own.login.updated_at.astimezone(dt.UTC).isoformat()
    fields = own.fields_of(entity) if entity else ""
    asked_as = (own.login.id, edited, source_id, own.source.target, entity, fields, record_id)
    return ":".join(map(str, ("oc8:world:seen", sight.tenant_id, *asked_as)))


def _nothing(sight: WorldSight) -> _Name:
    """Looked up and kept with every step, so that nobody can tell by the time of the
    cache whether there was a record."""
    return next(iter(sight.own)), "", NO_RECORD


def _redis() -> redis.Redis:
    return redis.from_url(get_settings().redis_url, decode_responses=True)


async def _cached[T](sight: WorldSight, work: Callable[[redis.Redis], Awaitable[T]]) -> T | None:
    """None when the cache is away, or slow: it is not asked again in this question."""
    if sight.asking.no_cache:
        return None
    client = _redis()
    try:
        async with asyncio.timeout(_REDIS_WITHIN_S):
            return await work(client)
    except (redis.RedisError, OSError, TimeoutError) as exc:
        logger.warning("map: no kept answers: %s", type(exc).__name__)
        sight.asking.no_cache = True
        return None
    finally:
        # Not politely: that would wait for one that hangs.
        await client.connection_pool.disconnect(inuse_connections=True)


async def _kept(sight: WorldSight, names: Collection[_Name]) -> dict[_Name, _Told]:
    """What the login was told in the last minutes."""
    listed = [_nothing(sight), *names]

    async def read(client: redis.Redis) -> list[str | None]:
        return typing.cast(list[str | None], await client.mget([_key(sight, n) for n in listed]))

    values = await _cached(sight, read) or [None] * len(listed)
    known = zip(listed[1:], values[1:], strict=True)
    return {name: typing.cast(_Told, value) for name, value in known if value in _TOLD}


async def _keep(sight: WorldSight, said: Mapping[_Name, _Told]) -> None:
    async def write(client: redis.Redis) -> None:
        async with client.pipeline(transaction=False) as pipe:
            for name, told in {_nothing(sight): "nothing", **said}.items():
                pipe.set(_key(sight, name), told, ex=KEPT_S)
            await pipe.execute()

    await _cached(sight, write)


__all__ = [
    "MOST_ASKED",
    "AllNaming",
    "Readers",
    "SeenRef",
    "WorldSight",
    "all_naming",
    "as_told",
    "askable",
    "confirmed",
    "departments_shown",
    "known",
    "may_open_world",
    "naming",
    "near",
    "newest",
    "persons_named",
    "released",
    "released_to",
    "searched",
    "visible",
    "with_keys",
    "world_sight",
]
