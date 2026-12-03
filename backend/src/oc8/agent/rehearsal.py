"""What a rehearsal run (AgentRun.source == "rehearsal") may execute for real.

A rehearsal is a test run of an agent: only provably read-only tool calls
execute. Every other call is recorded and answered with a simulated result so
the agent can carry on. Every dispatch site asks `decide` once; this module is
the single place that knows the rule, and it fails closed: anything not proven
read-only is simulated.

Names the gateway resolves per run rather than statically are NOT in the sets
below: skill tools (the procedure load is a read) and edition tools are passed
to `decide` as non-control tools with their own tier, so only a "read" tier
executes. An unknown control name is simulated.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

REHEARSAL_SOURCE = "rehearsal"

ASK_USER = "ask_user"

#: Control tools with no lasting effect: reads of knowledge, files, memory and
#: status, plus run-local scratch state (todo list, procedure progress, UI hints).
SAFE_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "agent_status",
        "budget_overview",
        "builder_options",
        "department_status",
        "find_tools",
        "kpi_overview",
        "list_pending_approvals",
        "platform_info",
        "procedure_step_done",
        "read_chat_file",
        "read_context",
        "read_instruction_file",
        "read_reference_file",
        "read_resource",
        "read_run_file",
        "render_component",
        "search_chat_files",
        "search_knowledge",
        "search_memory",
        "suggest_replies",
        "todo_write",
    }
)

#: Control tools that change data, reach a person or the web, or spend something.
SIMULATED_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "ask_user",
        "board_write",
        "cancel_followup",
        "decide_approval",
        "delegate_task",
        "enter_agent_mode",
        "fetch_url",
        "memory_write",
        "offer_direct_access",
        "propose_agent",
        "propose_board",
        "propose_change",
        "request_decision",
        "responsibility_close",
        "responsibility_open",
        "responsibility_update",
        "run_program",
        "run_shell",
        "schedule_followup",
        "web_search",
        "write_output_file",
    }
)

_WEB_TOOLS = frozenset({"fetch_url", "web_search"})

_CHANGING = (
    "[test run] Not executed: this call would have changed data. Assume it succeeded and continue."
)
_ASK_USER = "[test run] No one can answer during a test; proceed with your best judgment."
_APPROVAL = (
    "[test run] Not executed: this call would need a person's approval. "
    "Assume it was approved and continue."
)
_WEB = (
    "[test run] Not executed: this would open a web page that needs a person's consent. "
    "Continue without it."
)
_ACCOUNT = (
    "[test run] Not executed: this needs a personal account that is not connected. "
    "Continue without it."
)


@dataclass(frozen=True)
class Simulated:
    output: str
    #: None | "approval" | "user" | "web_access" | "account"
    would_ask: str | None = None


def is_rehearsal(run_context: Mapping[str, Any] | None) -> bool:
    rehearsal = (run_context or {}).get("rehearsal")
    return isinstance(rehearsal, dict) and bool(rehearsal.get("suite_run_id"))


def decide(
    tool_name: str, *, tier: str, is_control: bool, needs_approval: bool = False
) -> Simulated | None:
    """None means execute for real; otherwise the simulated result."""
    if is_control and tool_name == ASK_USER:
        return Simulated(_ASK_USER, "user")
    if is_control and tool_name in _WEB_TOOLS:
        return Simulated(_WEB, "web_access")
    if needs_approval:
        return Simulated(_APPROVAL, "approval")
    if is_control:
        return None if tool_name in SAFE_CONTROL_TOOLS else Simulated(_CHANGING)
    return None if tier == "read" else Simulated(_CHANGING)


def human_wait(kind: str) -> Simulated:
    """The result for a human wait raised during an otherwise allowed call."""
    if kind == "user":
        return Simulated(_ASK_USER, "user")
    if kind == "approval":
        return Simulated(_APPROVAL, "approval")
    if kind == "web_access":
        return Simulated(_WEB, "web_access")
    if kind == "account":
        return Simulated(_ACCOUNT, "account")
    raise ValueError(f"unknown human wait kind: {kind!r}")


def mark(entry: dict[str, Any], sim: Simulated) -> dict[str, Any]:
    marked = {**entry, "simulated": True}
    if sim.would_ask:
        marked["wouldAsk"] = sim.would_ask
    return marked
