"""A read with the agent's own connection outside a run: what the setup of
a record rule reads (the real-example test of a check path, the record's
field names, a schema resource).

Safety properties, the same as the lookup before a call
(`guardrails.lookup`):

- **The run's identity.** The connection is resolved as a run resolves
  it (`runtime.executor._resolve_mcp_connection`): the agent's pinned
  login, else the department's default login, else the department's
  connected systems (`connections.usable.department_connections`, the
  oldest of a name wins), else the integration's row a run is handed
  (`runtime_env.integration_connections`). Its launch environment comes
  from the run path itself (`runtime_env.run_mcp_env`, for a run that
  acts for nobody): the agent's fixed access, the login its department
  chose, the row's copied login, the organisation's single login -- in the
  resolver's order (`connections.login.resolve_login`). An agent that acts
  with each person's own login (access "user") has no one identity to
  test with: the read is refused (`personal_login`). A resolution a run
  would fail on fails here too, so a setup read never uses another
  identity than the agent's runs. It resolves with the live
  `agent.narrowing`, so a working-copy re-pin tests with the working
  copy's login.
- **Read-only, proven.** `setup_read` calls a tool only when
  `lookup.lookup_permitted` allows it, under both the published version's
  rules and the working copy's (the stricter wins); a write or outward tool
  is never called. `setup_read_resource` reads an MCP resource (read-only
  by protocol) of a connection assigned to the agent with the right to
  read.
- **Its asker's data rights.** The read uses the organisation's login, so
  what it tells -- a value, or whether a record matches -- is held to the
  signed-in person who asks for it (`member_id`), by the decision a run's
  call gets (`data_rights.decide`), the agent's review period included.
  Nobody known is refused (`NO_DATA_ACCESS`). Field names are for every
  editor: `field_names_only`, and a schema resource.
- **Strict limit.** `SETUP_TIMEOUT_S` per read (10 s: a setup read may
  have to open the bridge session and pay its handshake); on the deadline
  the read is cancelled and not awaited (`lookup.within_deadline`).
- **Its own identity's session.** The read is pooled like a run's call,
  under the identity a run acting for nobody has (the agent's department,
  no person), and gated with that identity's tool listing. Another
  identity's listing can only refuse: a read is refused when any warm
  listing of the connection hints the tool is destructive or not read-only,
  and nothing else of it is used or returned.
- **One failure.** Anything that goes wrong is `SetupReadFailed` (try again
  later); a read the gate refuses is `SetupReadRefused`. Neither carries
  the far system's words, and a failure logs only the exception's type,
  the tool and the connection.
- **No new data channel.** The response goes to the caller only (the
  setup test, which keeps the compared value and the example's id); it is
  never stored, logged, audited or handed to a model here.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Mapping
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.mcp_auth import mcp_auth
from oc8.guardrails.lookup import DeadlinePassed, lookup_permitted, within_deadline
from oc8.guardrails.runtime import GuardrailContext, load_guardrail_context, threshold_of

if TYPE_CHECKING:
    from oc8.connections.runtime_env import McpLaunchEnv

logger = logging.getLogger(__name__)

#: The most one setup read may take. Longer than a lookup before a call
#: (`LOOKUP_TIMEOUT_S`): a setup read opens a fresh bridge session.
SETUP_TIMEOUT_S: Final = 10.0


class SetupReadError(Exception):
    """A setup read that did not answer."""


class SetupReadFailed(SetupReadError):
    """The read failed (unreachable, timeout, error); try again later."""


#: `SetupReadRefused.reason`: the agent acts with each person's own login.
PERSONAL_LOGIN: Final = "personal_login"


#: `SetupReadRefused.reason`: the person who asks may not see the data.
NO_DATA_ACCESS: Final = "no_data_access"


class SetupReadRefused(SetupReadError):
    """The read may not be made. `reason`: `not_allowed` (the agent's rules
    or rights), `PERSONAL_LOGIN` or `NO_DATA_ACCESS`."""

    def __init__(self, what: str, *, reason: str = "not_allowed") -> None:
        super().__init__(what)
        self.reason = reason


async def _connection(
    db: AsyncSession, agent: m.Agent, name: str, contexts: list[GuardrailContext]
) -> m.McpConnection:
    """The connection named `name` a run of `agent` would use (module
    docstring). `contexts`: the agent's rules (`_contexts`); an
    integration's row is reached only through a policy every one enables."""
    # Deferred: the executor reaches the runtimes, which reach this package.
    from oc8.connections.runtime_env import integration_connections
    from oc8.connections.usable import department_connections
    from oc8.runtime.executor import _resolve_mcp_connection

    choice = await _resolve_mcp_connection(
        db, agent=agent, run_context={}, narrowing=agent.narrowing
    )
    if choice.error is not None:
        raise SetupReadFailed("connection_unresolved")
    if choice.pinned:
        found = next((c for c in choice.connections if c.name == name), None)
    elif agent.department_id is not None:
        rows = (await db.execute(department_connections(agent.department_id))).scalars()
        found = next((c for c in rows if c.name == name), None)  # oldest first
    else:
        found = None
    if found is None and not choice.pinned:
        policies = [ctx.assigned.get(name) for ctx in contexts]
        policy = policies[0] if policies else None
        if policy is not None and all(p is not None and p.enabled for p in policies):
            reached = await integration_connections(
                db, agent=agent, policies={name: policy}, have=set()
            )
            found = next((c for c in reached if c.name == name), None)
    if found is None:
        raise SetupReadFailed("connection_unreachable")
    return found


async def _contexts(db: AsyncSession, agent: m.Agent) -> list[GuardrailContext]:
    """The agent's rules as a run reads them: the published version's and
    the working copy's (both must allow a read)."""
    from oc8.agents.versioning import resolved_payload, snapshot_agent

    dept = await db.get(m.Department, agent.department_id) if agent.department_id else None
    frame = dict(dept.frame or {}) if dept is not None else {}
    payloads = [await snapshot_agent(db, agent)]
    published = await resolved_payload(db, agent, agent.current_version_id)
    if published is not None:
        payloads.append(published)
    return [
        await load_guardrail_context(
            db,
            tenant_id=agent.tenant_id,
            agent_id=agent.id,
            payload=payload,
            frame=frame,
            agent_threshold_eur=threshold_of(agent.presentation),
        )
        for payload in payloads
    ]


def _annotations(
    conn: m.McpConnection, tool: str, identity: mcp_pool.SessionIdentity
) -> Mapping[str, Any] | None:
    """The tool's MCP annotations from this process's warm listing of the
    identity the read acts as, if any -- never another identity's: another
    person's or department's account may list the tool otherwise."""
    for listed in mcp_pool.warm_tools(conn.id, identity=identity) or ():
        if getattr(listed, "name", None) == tool:
            found = getattr(listed, "annotations", None)
            return found if isinstance(found, Mapping) else None
    return None


def _hinted_unsafe_anywhere(conn: m.McpConnection, tool: str) -> bool:
    """Whether ANY identity's warm listing of the connection hints that the
    tool changes or destroys something -- the hints `lookup_permitted`
    refuses on (`readOnlyHint` false, `destructiveHint`). Annotations may
    only ever refuse more: the read's own identity rarely has a warm listing
    (sessions are kept per person), and a hint another account reports must
    still bite. Nothing from another identity's listing is used otherwise."""
    for listing in mcp_pool.warm_listings(conn.id):
        for listed in listing:
            if getattr(listed, "name", None) != tool:
                continue
            found = getattr(listed, "annotations", None)
            if isinstance(found, Mapping) and (
                found.get("readOnlyHint") is False or found.get("destructiveHint")
            ):
                return True
    return False


async def _launch(db: AsyncSession, agent: m.Agent, conn: m.McpConnection) -> McpLaunchEnv:
    """The connection's launch, as a run of `agent` that acts
    for nobody resolves it (module docstring): the run path's own
    `run_mcp_env`, with a run that is never stored and records nothing.
    Refuses (`PERSONAL_LOGIN`) an agent acting with each person's login."""
    from oc8.connections.access import ConnectionRequired
    from oc8.connections.integrations import integration_for_connection
    from oc8.connections.runtime_env import run_mcp_env

    if integration_for_connection(conn) is not None:
        access = await db.scalar(
            select(m.AgentToolAccess).where(
                m.AgentToolAccess.agent_id == agent.id, m.AgentToolAccess.tool_key == conn.name
            )
        )
        if access is not None and access.mode == "user":
            raise SetupReadRefused(conn.name, reason=PERSONAL_LOGIN)
    # No person, no chat, no trigger: steps 1 (fixed access), 3 to 5 of the
    # resolver's order apply. Not added to the session: never stored.
    run = m.AgentRun(
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        agent_version_id=agent.current_version_id,
        source="manual",
        context={},
    )
    try:
        launch = await run_mcp_env(db, run=run, conn=conn, right="read", record=False)
    except ConnectionRequired as exc:
        if exc.reason == "no_acting_person":
            # A sign-in integration without an app's setup: each person's own.
            raise SetupReadRefused(conn.name, reason=PERSONAL_LOGIN) from None
        raise
    return launch


async def _pool_launch(db: AsyncSession, agent: m.Agent, conn: m.McpConnection) -> dict[str, Any]:
    """What `mcp_pool` takes for the read, built like every call's
    (`runtime_env.pool_launch`)."""
    from oc8.connections.runtime_env import pool_launch

    return pool_launch(conn, await _launch(db, agent, conn))


async def _bounded[T](aw: Awaitable[T], *, what: str, conn: m.McpConnection) -> T:
    try:
        return await within_deadline(aw, time.monotonic() + SETUP_TIMEOUT_S)
    except DeadlinePassed:
        logger.warning("guardrail setup read timed out: %s on %s", what, conn.name)
        raise SetupReadFailed("timeout") from None
    except Exception as exc:
        logger.warning(
            "guardrail setup read failed: %s reading %s on %s", type(exc).__name__, what, conn.name
        )
        raise SetupReadFailed("error") from None


async def _may_see(
    db: AsyncSession,
    agent: m.Agent,
    conn: m.McpConnection,
    *,
    member_id: uuid.UUID | None,
    tool: str,
    arguments: Mapping[str, Any],
    field_names_only: bool = False,
) -> bool:
    from oc8.data_rights.asker import Asker
    from oc8.data_rights.decide import decide_data
    from oc8.data_rights.releases import live_member

    if member_id is None or await live_member(db, member_id) is None:
        return False
    if field_names_only:
        return True
    verdict = await decide_data(
        db,
        asker=Asker("person", member_id),
        agent=agent,
        conn=conn,
        tool=tool,
        arguments=arguments,
        # The read never uses the person's own login.
        own_account=False,
    )
    return verdict.allowed


async def may_see_read(
    db: AsyncSession,
    agent: m.Agent,
    *,
    member_id: uuid.UUID | None,
    connection: str,
    tool: str,
    arguments: Mapping[str, Any],
) -> bool:
    """Whether the person may see what an earlier `setup_read` told: a value
    kept from it is not shown to every editor. False when in doubt."""
    try:
        conn = await _connection(db, agent, connection, await _contexts(db, agent))
        return await _may_see(db, agent, conn, member_id=member_id, tool=tool, arguments=arguments)
    except Exception as exc:
        logger.warning("whether a read may be seen could not be told: %s", type(exc).__name__)
        return False


async def setup_read(
    db: AsyncSession,
    agent: m.Agent,
    *,
    member_id: uuid.UUID | None,
    connection: str,
    tool: str,
    arguments: dict[str, Any],
    field_names_only: bool = False,
) -> str:
    """The text output of read tool `tool` of the agent's `connection`
    called with `arguments` for the signed-in person `member_id`; see the
    module docstring. `field_names_only`: the caller gives nothing but field
    names on, so no data right is needed. Raises `SetupReadRefused` or
    `SetupReadFailed`."""
    if agent.is_tenant_assistant:
        raise SetupReadRefused(tool)

    def _permitted(annotations: Mapping[str, Any] | None) -> bool:
        auth = mcp_auth(conn)
        cfg = conn.config if isinstance(conn.config, dict) else {}
        return all(
            lookup_permitted(
                ctx,
                connection=conn.name,
                read_tool=tool,
                scopes=auth.tool_scopes,
                config=cfg,
                annotations=annotations,
                arguments=arguments,
                value_spec=auth.value_spec,
                attribute_specs=auth.guardrail_attribute_specs,
            )
            for ctx in contexts
        )

    try:
        contexts = await _contexts(db, agent)
        conn = await _connection(db, agent, connection, contexts)
        # Without a listing first: a read the gate refuses anyway resolves
        # no account (annotations only ever refuse more).
        permitted = _permitted(None)
        may_see = permitted and await _may_see(
            db,
            agent,
            conn,
            member_id=member_id,
            tool=tool,
            arguments=arguments,
            field_names_only=field_names_only,
        )
    except SetupReadError:
        raise
    except Exception as exc:
        logger.warning(
            "guardrail setup read failed: %s before reading %s on %s",
            type(exc).__name__,
            tool,
            connection,
        )
        raise SetupReadFailed("error") from None
    if not permitted:
        raise SetupReadRefused(tool)
    if not may_see:
        raise SetupReadRefused(tool, reason=NO_DATA_ACCESS)
    try:
        pool = await _pool_launch(db, agent, conn)
    except SetupReadError:
        raise
    except Exception as exc:
        logger.warning(
            "guardrail setup read has no launch environment: %s on %s",
            type(exc).__name__,
            conn.name,
        )
        raise SetupReadFailed("environment") from None
    try:
        # Then with the listing of the identity the read acts as, and refused
        # outright when any account's listing hints the tool is unsafe.
        permitted = _permitted(
            _annotations(conn, tool, pool["identity"])
        ) and not _hinted_unsafe_anywhere(conn, tool)
    except Exception as exc:
        logger.warning(
            "guardrail setup read failed: %s before reading %s on %s",
            type(exc).__name__,
            tool,
            connection,
        )
        raise SetupReadFailed("error") from None
    if not permitted:
        raise SetupReadRefused(tool)
    output = await _bounded(
        mcp_pool.call(
            conn.id,
            tool=tool,
            arguments=dict(arguments),
            # No run files: binary content of a setup read is never kept.
            files=None,
            # Only reads run here: retried when throttled.
            read=True,
            system=conn.name,
            **pool,
        ),
        what=tool,
        conn=conn,
    )
    if not isinstance(output, str):
        raise SetupReadFailed("unparseable")
    return output


async def setup_read_resource(
    db: AsyncSession, agent: m.Agent, *, connection: str, uri: str
) -> str:
    """The body of MCP resource `uri` of the agent's `connection`, through
    the same connection, environment and timeout as `setup_read`. Refused
    unless the connection is assigned to the agent with the right to read.
    For a resource that describes fields only: no data right is asked for."""
    if agent.is_tenant_assistant:
        raise SetupReadRefused(uri)
    try:
        contexts = await _contexts(db, agent)
        conn = await _connection(db, agent, connection, contexts)
    except SetupReadError:
        raise
    except Exception as exc:
        logger.warning(
            "guardrail setup read failed: %s before reading a resource on %s",
            type(exc).__name__,
            connection,
        )
        raise SetupReadFailed("error") from None
    for ctx in contexts:
        policy = ctx.assigned.get(conn.name)
        if policy is None or not policy.enabled or not policy.read:
            raise SetupReadRefused(uri)
    try:
        pool = await _pool_launch(db, agent, conn)
    except SetupReadError:
        raise
    except Exception as exc:
        logger.warning(
            "guardrail setup read has no launch environment: %s on %s",
            type(exc).__name__,
            conn.name,
        )
        raise SetupReadFailed("environment") from None
    output = await _bounded(
        mcp_pool.read_resource(conn.id, uri=uri, **pool),
        what="a resource",
        conn=conn,
    )
    if not isinstance(output, str):
        raise SetupReadFailed("unparseable")
    return output
