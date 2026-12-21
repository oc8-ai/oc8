"""Warm a run leg's MCP sessions while its first model turn runs (spec D3).

A bridge's handshake is the expensive part of a tool call (~3 s for Odoo,
`mcp_pool`). Without a warm-up the run's first call pays it. A leg's first
model turn takes seconds of its own, so the handshake is started next to it
and is over, or well under way, by the time the model asks for a tool.

**Why here, in the backend.** One uvicorn process holds `/step`, `/tools`
and the gateway, and the pool is per process: a session belongs to the
process that holds its pipe. A warm-up in the worker that starts the run
would warm a pool no call ever uses. So the leg's first `/step` starts it
(`internal_agent.step`), in the process that will serve the calls.

**Only when that step lists no tools.** A step that lists tools (no
`tool_schemas` on the run yet) opens, and keeps, the very same sessions on
its own path; a warm-up beside it would only race it. So the warm-up runs on
a leg that resumes a run whose tools are already known.

**What it may open.** Exactly what the run's next call would get: every
connection the run may reach (`mcp_gateway._connections`) that the agent's
policy enables, resolved by `run_mcp_env` -- the same access decision a call
makes, so a revoked access, seat or login opens nothing -- and launched
through `pool_launch`, so the session lands on the key the call uses. It
passes no tool, so nothing is audited, `record=False`, so a missing
account asks for nothing on the run, and `clear=False`, so a stale prompt
or notice stays: the warm-up writes nothing to the run and never holds its
row lock. A launch that may not be kept (a
listing without any account) is not warmed. The pool decides the rest
(`mcp_pool.warm`): no session for a key that has one live or opening, none
over a cap, and nothing taught to the adaptive limit.

**What it never does.** Raise into the step, hold the database while a
bridge starts, carry a run's files or the request's context (its task has
a context of its own), or log more than a connection's name and an
exception's type -- never an environment, a header or a tool's output.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from typing import Any

from oc8.agent import mcp_pool

logger = logging.getLogger(__name__)

#: The warm-ups running now: a task nobody references may be collected
#: before it is done.
_TASKS: set[asyncio.Task[int]] = set()


def start_warm_up(tenant_id: uuid.UUID, run_id: uuid.UUID) -> asyncio.Task[int]:
    """Warm the run's sessions in the background and return at once. The
    task runs in a context of its own: it carries none of the caller's (no
    run's files, nothing of the request)."""
    task = asyncio.get_running_loop().create_task(
        warm_run(tenant_id, run_id), context=contextvars.Context()
    )
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def cancel_all() -> None:
    """Cancel the warm-ups still running and wait for them to end. For the
    app's shutdown: a warm-up must not outlive the loop that holds its
    bridge."""
    tasks = list(_TASKS)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def warm_run(tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
    """Open a session for each connection the run may use and has none for
    yet; return how many were opened. Never raises."""
    try:
        launches = await _launches(tenant_id, run_id)
    except Exception as exc:
        logger.info("mcp warm-up of run %s skipped: %s", run_id, type(exc).__name__)
        return 0
    opened = await asyncio.gather(
        *(_warm(name, connection_id, pool) for name, connection_id, pool in launches)
    )
    return sum(opened)


async def _launches(
    tenant_id: uuid.UUID, run_id: uuid.UUID
) -> list[tuple[str, uuid.UUID, dict[str, Any]]]:
    """Each connection to warm: its name, id and `pool_launch` arguments.
    The database is done with before any bridge starts.

    Committed like a call's resolution: resolving an access may refresh an
    OAuth token, and a rotated refresh token must not be lost."""
    # Deferred: the gateway imports the agent package.
    from oc8 import models as m
    from oc8.agents.versioning import resolve_version
    from oc8.api.mcp_gateway import _connections, _guardrails
    from oc8.connections.runtime_env import pool_launch, run_mcp_env
    from oc8.db.session import tenant_session

    out: list[tuple[str, uuid.UUID, dict[str, Any]]] = []
    async with tenant_session(tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        if run is None:
            return out
        agent = await db.get(m.Agent, run.agent_id)
        if agent is None:
            return out
        dept = await db.get(m.Department, agent.department_id) if agent.department_id else None
        pinned = await resolve_version(db, run, agent)
        policies = (await _guardrails(db, agent, pinned, dept)).assigned
        for conn in await _connections(db, run, dept):
            policy = policies.get(conn.name)
            if policy is None or not policy.enabled:
                continue
            try:
                launch = await run_mcp_env(db, run=run, conn=conn, record=False, clear=False)
            except Exception as exc:
                # No usable account (revoked, never connected): nothing to warm.
                _log_skip(conn.name, exc)
                continue
            if launch.reusable:
                out.append((conn.name, conn.id, pool_launch(conn, launch)))
    return out


async def _warm(name: str, connection_id: uuid.UUID, pool: dict[str, Any]) -> int:
    try:
        return 1 if await mcp_pool.warm(connection_id, **pool) else 0
    except Exception as exc:
        # The real call opens the session again and reports what failed.
        _log_skip(name, exc)
        return 0


def _log_skip(name: str, exc: BaseException) -> None:
    # The type only: a message may quote the environment or the far system.
    logger.info("mcp warm-up of connection %s skipped: %s", name, type(exc).__name__)
