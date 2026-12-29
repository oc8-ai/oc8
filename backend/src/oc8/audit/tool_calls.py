"""The audit record of a tool call and its outcome (spec §5.7).

Every runtime -- the in-process engine, the isolated control plane and the MCP
gateway -- audits a call as `tool.call:<tool>` (the decision) and, when the call
was dispatched, as `tool.result:<tool>` (the outcome). Both name the run and,
for a chat run, the chat, so an admin can trace a call to where it came from.

The result event carries the outcome and the duration and nothing else: a tool
result can hold customer data or secrets, and the chain cannot be redacted
afterwards. For the same reason the call event leaves out the arguments of the
tools of the company overview and of what is a member's own (`told_arguments`):
they are what somebody looked for. And a note that is refused as it holds a
credential leaves none behind, here, in the run's own trace and transcript or with a plugin's
hook (`kept_arguments`).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.audit.chain import append_event
from oc8.world.tool_schemas import MAP_TOOL_NAMES

logger = logging.getLogger(__name__)

#: Core tools whose arguments the audit does not tell. All calls of them: which one
#: turns out private is known only after the answer, and leaving the words out of
#: those alone would tell which they are.
OWN_TOOL_NAMES: Final = MAP_TOOL_NAMES


def kept_arguments(tool: str, arguments: Mapping[str, Any], *, core: bool) -> dict[str, Any]:
    """The arguments of a call as they may be stored: without the credentials for which a
    `memory_write` is refused (`memory.router.refuse_secrets`)."""
    if not core or tool != "memory_write":
        return dict(arguments)
    # Deferred: the Copilot package imports this module.
    from oc8.copilot.redaction import carries_secret_value, redact_value

    kept: dict[str, Any] = redact_value(dict(arguments))
    if kept.get("title") and carries_secret_value(f"{kept['title']}: {kept.get('content')}"):
        kept["content"] = "[redacted]"
    return kept


def told_arguments(
    tool: str, arguments: Mapping[str, Any], *, core: bool, nobodys: bool
) -> dict[str, Any]:
    """The arguments of a call as its `tool.call:<tool>` event may tell them.

    `core`: whether the call is one of the core tool of that name. A connection's tool
    may have the same name, and what it was asked to do is always told.

    `nobodys`: the call is refused and names no tool there is for the run. Nothing was
    done, and the words may have been meant for a tool of the overview. Whoever is not
    sure of either says no."""
    if nobodys or (core and tool in OWN_TOOL_NAMES):
        return {}
    return kept_arguments(tool, arguments, core=core)


def run_link(run_id: uuid.UUID | None, context: Mapping[str, Any] | None) -> dict[str, str]:
    """The `run_id` and, for a chat run, `chat_session_id` keys of a tool event.

    Empty for a call outside any run (a direct `run_agent` in a test)."""
    if run_id is None:
        return {}
    link = {"run_id": str(run_id)}
    session = (context or {}).get("chat_session_id")
    if session:
        link["chat_session_id"] = str(session)
    return link


async def audit_tool_result(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    tool: str,
    link: Mapping[str, str],
    connection: str | None,
    ok: bool,
    duration_ms: int,
    originating_operator: str | None,
    detail: Mapping[str, str | int] | None = None,
) -> None:
    """Stage the `tool.result:<tool>` event of a dispatched call.

    `detail` is what a core tool adds about its outcome (`ControlOutcome.
    result_detail`: a count, a provider name) -- never content. It cannot
    replace the keys set here.

    Never fails the call: a failure to stage it is logged and swallowed."""
    resource: dict[str, Any] = {**(detail or {}), "tool": tool, **link}
    if connection:
        resource["connection"] = connection
    resource["outcome"] = "ok" if ok else "error"
    resource["duration_ms"] = max(0, int(duration_ms))
    try:
        await append_event(
            db,
            tenant_id=tenant_id,
            actor_type="agent",
            actor_id=agent_id,
            category="tool_action",
            action=f"tool.result:{tool}",
            resource=resource,
            decision="allow",
            originating_operator=originating_operator,
        )
    except Exception:
        logger.warning("could not audit the result of tool %s", tool, exc_info=True)
