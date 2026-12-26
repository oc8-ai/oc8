"""The way to the data: which systems there are, where a record is and how to reach
it, and the few checked queries a capa declares about a kind of record.

A query is a live call of the asker's. It is offered and run only where that very call
would go through without anybody being asked, and with the login the call would have,
their own first. Its text is the capa's, only the ids are filled in, and nothing of the
answer is stored.

What is hidden, what is not there and what may not be asked get one answer (`Nothing`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.touched import system_key
from oc8.db.lists import one_of
from oc8.ids import uuid_or_none
from oc8.world.contract import WITHIN_A_THING
from oc8.world.fetch import query_arguments, run_declared
from oc8.world.problems import Problem, WorldProblem
from oc8.world.read import Marks, visible_refs
from oc8.world.sight import (
    MOST_ASKED,
    SeenRef,
    WorldSight,
    confirmed,
    naming,
    visible,
    world_sight,
)
from oc8.world.sources import Login, login_of, mapped, organisation_login, place_of
from oc8.world.translate import as_id

if TYPE_CHECKING:
    from oc8.authz.pdp import ToolPolicy, UsageLimit
    from oc8.capas.manifest import ToolPackConnection
    from oc8.connections.integrations import Integration
    from oc8.data_rights.asker import Asker
    from oc8.guardrails.runtime import GuardrailContext
    from oc8.world.contract import QueryDecl, WorldDecl

#: The most records one query is asked about.
MOST_IDS: Final = MOST_ASKED


@dataclass(frozen=True)
class SystemEntry:
    """A connected system, as far as the asker reaches it."""

    system: str
    kinds: list[str]
    areas: list[str]


@dataclass(frozen=True)
class SystemMap:
    systems: list[SystemEntry]
    silent: list[str]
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
class QueryResult:
    system: str
    kind: str
    #: Each with its `id` and the fields the query names.
    records: list[dict[str, Any]]
    #: There are more than these.
    more: bool
    #: The record has more visible addresses and people than were asked about.
    capped: bool
    #: Why there is no answer: then `records` says nothing.
    problem: Problem | None
    silent: list[str]
    by_own_login: bool
    made_from: Marks


@dataclass(frozen=True)
class Nothing:
    """No such record or query for this asker: which of them it is, is not said."""

    made_from: Marks


# ------------------------------------------------------------------ the system map


async def system_map(db: AsyncSession, sight: WorldSight) -> SystemMap:
    """The systems the asker reaches, with the kinds of data and the areas. Of one they
    have a login to, it says itself which kinds that opens."""
    await confirmed(db, sight, [])
    rows = await db.execute(
        select(m.WorldSource.id, m.McpConnection)
        .join(m.McpConnection, m.McpConnection.id == m.WorldSource.connection_id)
        .where(m.WorldSource.tenant_id == sight.tenant_id, one_of(m.WorldSource.id, sight.kinds))
    )
    kinds: dict[str, set[str]] = {}
    areas: dict[str, set[str]] = {}
    for source_id, conn in rows.tuples():
        if (found := mapped(conn)) is None:
            continue
        declared, world = found
        for entity in _reached(sight, source_id):
            name = sight.systems[source_id]
            kinds.setdefault(name, set()).update(world.entities[entity].kinds)
            areas.setdefault(name, set()).add(declared.data_areas[entity])
    return SystemMap(
        [SystemEntry(name, sorted(kinds[name]), sorted(areas[name])) for name in sorted(kinds)],
        sorted(sight.silent),
        sight.by_own_login,
        _everything(sight),
    )


def _reached(sight: WorldSight, source_id: uuid.UUID) -> frozenset[str]:
    """The kinds that are released, or that the asker's own login opens. After a step
    in which the systems were asked."""
    own = sight.own.get(source_id)
    theirs = {
        kind for kind in (own.kinds if own else ()) if (source_id, kind) not in sight.asking.closed
    }
    return sight.kinds.get(source_id, frozenset()) | theirs


def _everything(sight: WorldSight) -> Marks:
    """What an answer rests on that says what there is not."""
    return sight.own_marks.union(*sight.entries.values())


# --------------------------------------------------------------------- the pointer


async def pointer(db: AsyncSession, sight: WorldSight, ref: SeenRef) -> Pointer:
    """Where a record the asker sees is, and how to reach it. Asks no system."""
    source = await db.get_one(m.WorldSource, ref.source_id)
    conn = await db.get_one(m.McpConnection, source.connection_id)
    tool, arguments, url = None, dict[str, Any](), None
    if (found := mapped(conn)) is not None:
        declared, world = found
        tool, arguments = _reading(declared, world, ref)
        own = sight.own.get(source.id)
        released = ref.entity in sight.kinds.get(source.id, ())
        login = own.login if own and not released else await login_of(db, source)
        url = _url(source, conn, declared, login, ref)
    return Pointer(sight.systems[source.id], ref.entity, ref.record_id, tool, arguments, url)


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


def _url(
    source: m.WorldSource,
    conn: m.McpConnection,
    declared: ToolPackConnection,
    login: Login | None,
    ref: SeenRef,
) -> str | None:
    from oc8.connections.integrations import integration_of_row
    from oc8.records.links import link_context, link_for

    integration = integration_of_row(conn)
    if login is None or integration is None or not _leads_to(conn, login, source):
        return None
    env: dict[str, str] = {}
    if isinstance(login, m.Credential):
        # The plain fields only: a secret is not in them.
        values = login.field_values or {}
        fields = integration.credential_env_fields
        env = {name: str(values[of]) for name, of in fields.items() if values.get(of)}
        base = declared.record_url.base_url_path if declared.record_url else []
        if base[:1] == ["env"] and base[-1] in fields and base[-1] not in env:
            return None  # else the capa's example address would be taken
    return link_for(link_context(conn, env), entity=ref.entity, ref=ref.record_id)


def _leads_to(conn: m.McpConnection, login: Login, source: m.WorldSource) -> bool:
    return (system_key(conn), place_of(conn, login)) == (source.system_key, source.target)


# --------------------------------------------------------------------- the queries


async def offered(
    db: AsyncSession, *, asker: Asker, agent: m.Agent | None, own_login: bool, ref_id: uuid.UUID
) -> Offered | Nothing:
    """The queries about a record that the asker may run. `agent` and `own_login`: as
    `world_sight`."""
    sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return Nothing(_everything(sight))
    asking = await _asking(db, sight, asker, agent, own_login, ref)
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
    db: AsyncSession,
    *,
    asker: Asker,
    agent: m.Agent | None,
    own_login: bool,
    ref_id: uuid.UUID,
    key: str,
) -> QueryResult | Nothing:
    """What a query on offer (`offered`) finds for the record now, and for a company its
    addresses and people as far as the asker sees them."""
    sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
    ref = (await visible_refs(db, sight, [ref_id])).get(ref_id)
    if ref is None:
        return Nothing(_everything(sight))
    asking = await _asking(db, sight, asker, agent, own_login, ref)
    query = asking.queries.get(key) if asking else None
    if asking is None or query is None:
        return Nothing(_everything(sight))
    about = [ref, *await _parts(db, sight, ref)]
    capped, about = len(about) > MOST_IDS, about[:MOST_IDS]
    ids = [as_id(one.record_id) for one in about]
    # The rules see the ids too.
    if not await asking.allows(query, ids) or not await asking.counts(query, ids):
        return Nothing(_everything(sight))
    records: list[dict[str, Any]] = []
    more, problem = False, None
    try:
        page = await run_declared(db, asking.source, query, login=asking.login, record_ids=ids)
        records, more = page.records, page.total > len(page.records)
    except WorldProblem as exc:
        problem = exc.code
    own = asking.login.owner_member_id is not None
    area = asking.declared.data_areas[query.entity]
    owner = f"member:{sight.member_id}" if own else area
    made_from = {f"{asking.source.system_key}:{owner}", *(one.mark for one in about)}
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
    )


async def _parts(db: AsyncSession, sight: WorldSight, ref: SeenRef) -> list[SeenRef]:
    """The addresses and people of a company that the asker sees, the newest first; one
    more than are asked about, if there are. Those that only their own login shows the
    system names: how many a list of the map holds would tell of hidden ones."""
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
    if sight.own:
        theirs = await naming(db, sight, [ref], most=MOST_IDS)
        rows |= {row.id: row for row in await db.scalars(of_it.where(one_of(part.id, theirs)))}
    seen = await confirmed(db, sight, list(rows.values()))
    # Whose it is, a bare one does not tell.
    return sorted((one for one in seen if not one.bare), key=_newest)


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

    def kind_of(self, query: QueryDecl) -> str:
        return self.world.entities[query.entity].kind

    def translations(self, text: str) -> dict[str, str]:
        from oc8.capas.discovery import find_plugin
        from oc8.capas.i18n import translations_for

        found = find_plugin(str((self.caller.conn.config or {}).get("_plugin_name", "")))
        return translations_for(found.i18n, text) if found is not None else {}

    async def allows(self, query: QueryDecl, ids: Sequence[int | str]) -> bool:
        """Whether the call would go through without anybody being asked."""
        from oc8.data_rights.areas import declared_call_areas
        from oc8.data_rights.decide import decide_data

        caller, arguments = self.caller, query_arguments(self.world, query, ids)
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
        hold = await reserve_usage(
            tenant_id=agent.tenant_id, agent_id=agent.id, tool_key=name, limits=limits
        )
        return hold.refusal is None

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
    own_login: bool,
    ref: SeenRef,
) -> _Asking | None:
    from oc8.connections.integrations import integration_of_row

    source = await db.get_one(m.WorldSource, ref.source_id)
    conn = await db.get_one(m.McpConnection, source.connection_id)
    found, integration = mapped(conn), integration_of_row(conn)
    if found is None or integration is None:
        return None
    declared, world = found
    caller = await _caller(db, sight, agent, own_login, conn.name)
    if caller is None or mapped(caller.conn) != found:
        return None
    login = await _login(db, sight, asker, own_login, caller, integration, source)
    if login is None:
        return None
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


async def _caller(
    db: AsyncSession, sight: WorldSight, agent: m.Agent | None, own_login: bool, name: str
) -> _Caller | None:
    """None: a call through the system `name` would not get as far as its rules."""
    from oc8.agents.versioning import resolve_version
    from oc8.connections.usable import agent_connections, direct_connection, member_departments_for
    from oc8.guardrails.runtime import load_guardrail_context, threshold_of

    payload: dict[str, Any] = {}
    if agent is not None:
        # As stored now: a run holds its agent for as long as it works.
        agent = await db.get(m.Agent, agent.id, populate_existing=True)
        if agent is None or agent.deleted_at is not None:
            return None
        payload = await resolve_version(db, None, agent)
    if agent is None or agent.is_tenant_assistant:
        # What Oscar may do for a person who is there is what they may do themselves.
        if sight.member_id is None or not own_login:
            return None
        departments = await member_departments_for(db, member_id=sight.member_id, tool_key=name)
        conn = await direct_connection(
            db,
            tenant_id=sight.tenant_id,
            tool_key=name,
            departments=departments,
            right="read",
            store=False,
        )
        if conn is None:
            return None
        return _Caller(
            conn,
            agent,
            departments=departments,
            member_id=sight.member_id,
            narrowing=payload.get("narrowing") or {},
            threshold=threshold_of(payload.get("presentation")),
        )
    department = await db.get_one(m.Department, agent.department_id)
    conns = await agent_connections(db, agent, names={name})
    conn = next((one for one in conns if one.name == name), None)
    if conn is None:
        return None
    rules = await load_guardrail_context(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        payload=payload,
        frame=department.frame or {},
        agent_threshold_eur=threshold_of(payload.get("presentation")),
    )
    return _Caller(conn, agent, rules)


async def _login(
    db: AsyncSession,
    sight: WorldSight,
    asker: Asker,
    own_login: bool,
    caller: _Caller,
    integration: Integration,
    source: m.WorldSource,
) -> Login | None:
    """The person's own login, else the one of the organisation that the call would run
    with. None where that leads to other records: their ids would mean others there."""
    from oc8.connections import login as logins
    from oc8.connections.access import (
        ConnectionRequired,
        live_chat,
        resolve_direct_access,
        resolve_tool_access,
    )
    from oc8.data_rights.asker import UNIDENTIFIED

    conn = caller.conn
    if sight.member_id is not None and own_login:
        choice = await logins.own_login(db, integration, sight.member_id)
        own = choice and (choice.credential or choice.oauth_connection)
        if own and _leads_to(conn, own, source):
            return own
    try:
        if caller.rules is None or caller.agent is None:
            assert caller.member_id is not None
            access = await resolve_direct_access(
                db, member_id=caller.member_id, conn=conn, right="read"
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
    if login.owner_member_id is not None or not _leads_to(conn, login, source):
        return None
    return login


def _view(caller: _Caller) -> Any:
    from oc8.agent.harness.stages.b_direct_access import DirectAccessView

    return DirectAccessView(caller.member_id, {caller.conn.name: tuple(caller.departments)})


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
    "pointer",
    "run_query",
    "system_map",
]
