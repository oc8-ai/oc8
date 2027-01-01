"""B1 -- classify a tool call into a risk tier (spec §5 B1).

Pure classification only: callers apply posture and gates after B0 ALLOW.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from oc8.agent.bulk_calls import delete_tool, linked_deletes, stands_for
from oc8.authz.pdp import required_right

RiskTier = Literal["read", "write", "destructive", "irreversible", "outward"]

_RANK: dict[RiskTier, int] = {
    "read": 0,
    "write": 1,
    "destructive": 2,
    "irreversible": 3,
    "outward": 4,
}

# Ruling 4: static tiers for control tools (not NeutralTool constructor edits).
_CONTROL_WRITE: frozenset[str] = frozenset(
    {
        "memory_write",
        "delegate_task",
        "write_output_file",
        "run_shell",
        "run_program",
        "propose_change",
        "propose_agent",
        "propose_board",
        "propose_solution",
        "decide_approval",
    }
)
_CONTROL_READ: frozenset[str] = frozenset(
    {
        "ask_user",
        # Touches no system: its own approval is the gate, so B5 must not ask again.
        "offer_direct_access",
        # Touches no connected system (internal board data, spec 6.4): posture
        # must never ask. The dispatch is the gate.
        "board_write",
        "todo_write",
        # Records into the run's own context; touches no system.
        "submit_result",
        "find_tools",
        "procedure_step_done",
        "search_knowledge",
        "search_chat_files",
        "read_chat_file",
        "fetch_url",
        "web_search",
        "search_memory",
        "render_component",
        "request_decision",
        # Tells the run's own person inside oc8 and their bound messengers;
        # oc8 picks the recipient, so it needs no approval of its own.
        "notify_owner",
        "read_reference_file",
        "read_instruction_file",
        "read_run_file",
        # Reads image files of the run's own workspace; changes nothing.
        "view_images",
        "list_pending_approvals",
        "department_status",
        "agent_status",
        "budget_overview",
        "platform_info",
        "kpi_overview",
        "builder_options",
        "find_templates",
        "enter_agent_mode",
        # Read what a solution may use, or dry-run a flow; change nothing.
        "solution_options",
        "check_flow",
        # Reads one agent's record schema with its own login, or reads words
        # with a model; changes nothing. The dispatch is the gate.
        "guardrail_setup",
        # Read what the asker may see; a query of `world_ask` is judged as the call it is.
        "colleague_find",
        "own_chats",
        "own_find",
        "world_ask",
        "world_connect",
        "world_find",
        "world_look",
        # Changes nothing: a card on which the person decides.
        "world_watch",
        # Kept in oc8, touches no system: posture must never ask. The tool is the gate.
        "world_note",
    }
)

CONTROL_TOOL_TIERS: dict[str, RiskTier] = {
    **{name: "write" for name in _CONTROL_WRITE},
    **{name: "read" for name in _CONTROL_READ},
}


def _raise(current: RiskTier, floor: RiskTier) -> RiskTier:
    return floor if _RANK[floor] > _RANK[current] else current


def _base_tier(tool: str, scopes: Mapping[str, Any] | list[Any] | None, *, core: bool) -> RiskTier:
    static = CONTROL_TOOL_TIERS.get(tool) if core else None
    if static is not None:
        return static
    return "read" if required_right(tool, scopes) == "read" else "write"


def classify_tier(
    tool: str,
    *,
    scopes: dict[str, Any] | list[Any] | None,
    config: dict[str, Any] | None,
    annotations: dict[str, Any] | None,
    arguments: dict[str, Any] | None = None,
    core: bool = True,
) -> RiskTier:
    """Classify one tool call. Higher sources never lower a tier.

    `core=False` says the name is a CONNECTION's tool even though it matches a
    core one (`b_authorize.is_core_call`): it is tiered by its scopes, like any
    other connection tool, never by the core tool's static tier.

    A tool that does to several records what another does to one
    (`agent.bulk_calls`) is never tiered below that one."""
    from oc8.agent.outward import is_outward_skipped

    tier = _base_tier(tool, scopes, core=core)

    if annotations:
        if annotations.get("destructiveHint"):
            tier = _raise(tier, "destructive")
        if (
            annotations.get("readOnlyHint")
            and tier == "write"
            and required_right(tool, scopes) == "read"
        ):
            tier = "read"

    cfg = config or {}
    if tool in (cfg.get("destructive_tools") or []):
        tier = _raise(tier, "destructive")
    if tool in (cfg.get("irreversible_tools") or []):
        tier = _raise(tier, "irreversible")
    if tool in (cfg.get("outward_tools") or []):
        skip = cfg.get("outward_skip_spec")
        skip_dict = skip if isinstance(skip, dict) else None
        if not is_outward_skipped(tool, arguments or {}, skip_dict):
            tier = _raise(tier, "outward")

    single = None if core and tool in CONTROL_TOOL_TIERS else stands_for(config, tool)
    if single is not None and stands_for(config, single) is None:
        one = classify_tier(
            single, scopes=scopes, config=config, annotations=None, arguments=None, core=False
        )
        tier = _raise(tier, one)
    return tier


def delete_tier(
    *, scopes: dict[str, Any] | list[Any] | None, config: dict[str, Any] | None
) -> RiskTier:
    """The tier of a delete inside a write's values: the delete tool's own."""
    tier = classify_tier(
        delete_tool(config) or "", scopes=scopes, config=config, annotations=None, core=False
    )
    return _raise(tier, "destructive")


def card_tier(
    tier: RiskTier,
    tool: str,
    arguments: dict[str, Any],
    *,
    scopes: dict[str, Any] | list[Any] | None,
    config: dict[str, Any] | None,
) -> RiskTier:
    """The tier a held call's card stores: `tier`, raised for a write whose
    values delete linked records, so nobody can allow it for good from a card."""
    if not linked_deletes(config, tool, arguments):
        return tier
    return _raise(tier, delete_tier(scopes=scopes, config=config))
