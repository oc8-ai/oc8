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

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.control_tools import CONTROL_TOOL_NAMES
from oc8.edition.tools import edition_tool_writes

REHEARSAL_SOURCE = "rehearsal"

ASK_USER = "ask_user"

#: Control tools with no lasting effect: reads of knowledge, files, memory and
#: status, plus run-local scratch state (todo list, procedure progress, UI hints).
SAFE_CONTROL_TOOLS: frozenset[str] = frozenset(
    {
        "agent_status",
        "budget_overview",
        "builder_options",
        "check_flow",
        "find_templates",
        "department_status",
        "find_tools",
        "kpi_overview",
        "list_pending_approvals",
        "platform_info",
        "procedure_step_done",
        "read_chat_file",
        "read_context",
        "colleague_find",
        "own_chats",
        "own_find",
        "read_instruction_file",
        "read_reference_file",
        "read_resource",
        "read_run_file",
        "render_component",
        "search_chat_files",
        "search_knowledge",
        "search_memory",
        "solution_options",
        "submit_result",
        "suggest_replies",
        "todo_write",
        "view_images",
        "world_ask",
        "world_connect",
        "world_find",
        "world_look",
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
        "guardrail_setup",
        "memory_write",
        "notify_owner",
        "offer_direct_access",
        "propose_agent",
        "propose_board",
        "propose_change",
        "propose_solution",
        "request_decision",
        "responsibility_close",
        "responsibility_open",
        "responsibility_update",
        "run_program",
        "run_shell",
        "schedule_followup",
        "web_search",
        "world_note",
        # Shows the person a card.
        "world_watch",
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


def is_rehearsal(run: Any) -> bool:
    """Whether `run` (an `AgentRun`, or None) is a rehearsal: its server-set
    `source` says so AND its context names what it rehearses -- a test suite
    (`suite_run_id`) or a batch's trial row (`batch_row_id`). The context
    alone never counts -- a trigger's payload is merged into it, so a
    `rehearsal` key there must not switch a real run into rehearsal
    behaviour."""
    if run is None or getattr(run, "source", None) != REHEARSAL_SOURCE:
        return False
    rehearsal = (getattr(run, "context", None) or {}).get("rehearsal")
    return isinstance(rehearsal, dict) and bool(
        rehearsal.get("suite_run_id") or rehearsal.get("batch_row_id")
    )


def _uuid(raw: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


def names_batch_row(run: Any) -> bool:
    """Whether `run` is a rehearsal of a batch's trial row rather than of a
    test suite: its context names a `batch_row_id`. Such a run is never
    graded, and every lookup of what it rehearses goes through its batch."""
    if not is_rehearsal(run):
        return False
    return bool(((getattr(run, "context", None) or {}).get("rehearsal") or {}).get("batch_row_id"))


async def rehearsed_batch(db: AsyncSession, run: m.AgentRun | None) -> m.AgentBatch | None:
    """The batch whose trial row the rehearsal `run` runs, or None.

    Found through the row the context names, and only when that row exists,
    is a trial row, and its batch belongs to the run's own organisation and
    agent: a context naming another agent's row finds nothing, so every
    caller fails closed."""
    if run is None or not names_batch_row(run):
        return None
    row_id = _uuid(((run.context or {}).get("rehearsal") or {}).get("batch_row_id"))
    if row_id is None:
        return None
    batch: m.AgentBatch | None = await db.scalar(
        select(m.AgentBatch)
        .join(m.AgentBatchRow, m.AgentBatchRow.batch_id == m.AgentBatch.id)
        .where(
            m.AgentBatchRow.id == row_id,
            m.AgentBatchRow.rehearsal.is_(True),
            m.AgentBatchRow.tenant_id == run.tenant_id,
            m.AgentBatch.tenant_id == run.tenant_id,
            m.AgentBatch.agent_id == run.agent_id,
        )
        .limit(1)
    )
    return batch


async def withholds_personal_accounts(db: AsyncSession, run: m.AgentRun | None) -> bool:
    """Whether `run` is a rehearsal that must not use the acting member's
    PERSONAL accounts (their own sign-in or login).

    A rehearsal acts as the member who started its suite, but a case may be
    written by a colleague: their case must not read the starter's mailbox.
    So the starter's own accounts are lent only to a case whose input AND
    expectation the starter wrote last -- not merely created. The input
    decides what the agent does; the expectation decides the verdict, which
    people without run reach can read, so a colleague's expectation ("pass
    only if the answer names X") would be an oracle on the starter's mail.

    Who wrote them is read from the snapshot the run was queued with
    (`suites.rehearsal_context`: `input_by`, `expectation_by`), so an edit
    while the suite runs changes nothing; the judge grades against the same
    snapshot. The suite (and so its starter) is found through the run's
    result row (`agent_run_id`) for the case the snapshot names, never from
    the context alone. Fails closed: anything that cannot be traced
    withholds. Any other run withholds nothing here.

    A batch's trial row acts as the batch's creator, who wrote its input and
    has no expectation to grade: their accounts are lent when the row exists
    and its batch is this agent's in this organisation (`rehearsed_batch`)
    with a creator; anything else withholds."""
    if run is None or getattr(run, "source", None) != REHEARSAL_SOURCE:
        return False
    snapshot = (run.context or {}).get("rehearsal")
    if not isinstance(snapshot, dict):
        return True
    if snapshot.get("batch_row_id"):
        batch = await rehearsed_batch(db, run)
        return batch is None or batch.created_by is None
    case_id = _uuid(snapshot.get("case_id"))
    input_by = _uuid(snapshot.get("input_by"))
    expectation_by = _uuid(snapshot.get("expectation_by"))
    if case_id is None or input_by is None or expectation_by is None:
        return True
    starter = await db.scalar(
        select(m.AgentTestSuiteRun.started_by)
        .select_from(m.AgentTestResult)
        .join(m.AgentTestSuiteRun, m.AgentTestSuiteRun.id == m.AgentTestResult.suite_run_id)
        .where(
            m.AgentTestResult.agent_run_id == run.id,
            m.AgentTestResult.case_id == case_id,
            m.AgentTestResult.tenant_id == run.tenant_id,
            m.AgentTestSuiteRun.agent_id == run.agent_id,
        )
        .limit(1)
    )
    return starter is None or input_by != starter or expectation_by != starter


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


def decide_dispatch(
    tool_name: str,
    *,
    edition: bool,
    skill: bool,
    tier: Callable[[], str],
    needs_approval: bool = False,
) -> Simulated | None:
    """`decide` for a call as the core dispatcher would route it
    (`execute_control_tool`): an edition tool first, then a control tool,
    then a skill load; anything else is a connection's tool, tiered by `tier`.

    An edition tool runs only when it is registered as not writing; one whose
    `writes` is unknown is a side effect."""
    if edition:
        writes = edition_tool_writes(tool_name)
        return decide(
            tool_name,
            tier="read" if writes is False else "modify",
            is_control=False,
            needs_approval=needs_approval,
        )
    if tool_name in CONTROL_TOOL_NAMES:
        return decide(tool_name, tier="read", is_control=True, needs_approval=needs_approval)
    if skill:
        return decide(tool_name, tier="read", is_control=False, needs_approval=needs_approval)
    return decide(tool_name, tier=tier(), is_control=False, needs_approval=needs_approval)


def changing_call() -> Simulated:
    """The result for a call that may have a side effect the rehearsal cannot
    see, decided outside `decide` (e.g. a plugin hook that would vet it)."""
    return Simulated(_CHANGING)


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
