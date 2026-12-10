"""A read with the agent's own connection outside a run: what the setup of
a record rule reads (the real-example test of a check path, the record's
field names, a schema resource).

Safety properties, the same as the lookup before a call
(`guardrails.lookup`):

- **The run's identity.** The connection is resolved exactly as a run
  resolves it (`runtime.executor._resolve_mcp_connection`): the agent's
  pinned login, else the department's default login, else the department's
  connected systems (`connections.usable.department_connections`, the
  oldest of a name wins). A resolution a run would fail on fails here too,
  so a setup read never uses another identity than the agent's runs.
  It resolves with the live `agent.narrowing`, so a working-copy re-pin
  tests with the working copy's login.
  Connections the agent reaches only through an integration's login
  resolver (no pin, no department row) are not reachable here.
- **Read-only, proven.** `setup_read` calls a tool only when
  `lookup.lookup_permitted` allows it, under both the published version's
  rules and the working copy's (the stricter wins); a write or outward tool
  is never called. `setup_read_resource` reads an MCP resource (read-only
  by protocol) of a connection assigned to the agent with the right to
  read.
- **Strict limit.** `SETUP_TIMEOUT_S` per read (10 s: a setup read opens a
  fresh, single-use bridge session, so it pays the handshake a pooled
  lookup does not); on the deadline the read is cancelled and not awaited
  (`lookup.within_deadline`).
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
from collections.abc import Awaitable, Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.http_tools import resolve_http_login
from oc8.agent.mcp_client import resolve_auth_header
from oc8.agent.mcp_env import resolve_mcp_env
from oc8.agent.mcp_requirements import wrap_with_requirements
from oc8.guardrails.lookup import DeadlinePassed, lookup_permitted, within_deadline
from oc8.guardrails.runtime import GuardrailContext, load_guardrail_context, threshold_of

logger = logging.getLogger(__name__)

#: The most one setup read may take. Longer than a lookup before a call
#: (`LOOKUP_TIMEOUT_S`): a setup read opens a fresh bridge session.
SETUP_TIMEOUT_S: Final = 10.0


class SetupReadError(Exception):
    """A setup read that did not answer."""


class SetupReadFailed(SetupReadError):
    """The read failed (unreachable, timeout, error); try again later."""


class SetupReadRefused(SetupReadError):
    """The agent may not make this read on its own."""


async def _connection(db: AsyncSession, agent: m.Agent, name: str) -> m.McpConnection:
    """The connection named `name` a run of `agent` would use (module
    docstring)."""
    # Deferred: the executor reaches the runtimes, which reach this package.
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


def _annotations(conn: m.McpConnection, tool: str) -> Mapping[str, Any] | None:
    """The tool's MCP annotations from this process's warm listing, if any."""
    for listed in mcp_pool.warm_tools(conn.id) or ():
        if getattr(listed, "name", None) == tool:
            found = getattr(listed, "annotations", None)
            return found if isinstance(found, Mapping) else None
    return None


async def _env(db: AsyncSession, agent: m.Agent, conn: m.McpConnection) -> dict[str, str]:
    """The connection's launch environment, as a run without a run row
    resolves it (`engine._open_mcp_session`)."""
    from oc8.connections.runtime_env import require_enabled

    await require_enabled(db, conn)
    cfg = conn.config if isinstance(conn.config, dict) else {}
    return await resolve_mcp_env(db, tenant_id=agent.tenant_id, cfg=cfg, connection_name=conn.name)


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


async def setup_read(
    db: AsyncSession,
    agent: m.Agent,
    *,
    connection: str,
    tool: str,
    arguments: dict[str, Any],
) -> str:
    """The text output of read tool `tool` of the agent's `connection`
    called with `arguments`; see the module docstring. Raises
    `SetupReadRefused` or `SetupReadFailed`."""
    from oc8.agent.engine import _mcp_auth

    if agent.is_tenant_assistant:
        raise SetupReadRefused(tool)
    try:
        conn = await _connection(db, agent, connection)
        auth = _mcp_auth(conn)
        cfg = conn.config if isinstance(conn.config, dict) else {}
        contexts = await _contexts(db, agent)
        permitted = all(
            lookup_permitted(
                ctx,
                connection=conn.name,
                read_tool=tool,
                scopes=auth.tool_scopes,
                config=cfg,
                annotations=_annotations(conn, tool),
                arguments=arguments,
                value_spec=auth.value_spec,
                attribute_specs=auth.guardrail_attribute_specs,
            )
            for ctx in contexts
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
    try:
        env = await _env(db, agent, conn)
    except Exception as exc:
        logger.warning(
            "guardrail setup read has no launch environment: %s on %s",
            type(exc).__name__,
            conn.name,
        )
        raise SetupReadFailed("environment") from None
    command, args = wrap_with_requirements(cfg.get("command", ""), cfg.get("args", []), cfg)
    output = await _bounded(
        mcp_pool.call(
            conn.id,
            command=command,
            args=args,
            env=env,
            tool=tool,
            arguments=dict(arguments),
            transport=conn.transport,
            server_url=conn.server_url or "",
            headers=resolve_auth_header(cfg, env),
            http_tools=list(cfg.get("http_tools", [])),
            login=resolve_http_login(cfg, env),
            reusable=False,
            # No run files: binary content of a setup read is never kept.
            files=None,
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
    unless the connection is assigned to the agent with the right to read."""
    if agent.is_tenant_assistant:
        raise SetupReadRefused(uri)
    try:
        conn = await _connection(db, agent, connection)
        contexts = await _contexts(db, agent)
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
        env = await _env(db, agent, conn)
    except Exception as exc:
        logger.warning(
            "guardrail setup read has no launch environment: %s on %s",
            type(exc).__name__,
            conn.name,
        )
        raise SetupReadFailed("environment") from None
    cfg = conn.config if isinstance(conn.config, dict) else {}
    command, args = wrap_with_requirements(cfg.get("command", ""), cfg.get("args", []), cfg)
    output = await _bounded(
        mcp_pool.read_resource(
            conn.id, command=command, args=args, env=env, uri=uri, reusable=False
        ),
        what="a resource",
        conn=conn,
    )
    if not isinstance(output, str):
        raise SetupReadFailed("unparseable")
    return output
