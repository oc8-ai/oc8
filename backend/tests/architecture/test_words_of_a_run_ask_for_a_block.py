"""While an administrator blocks a system, nobody reads what a run said that read it there on a
person's own login. The words of a run are kept in many places, and each asks the one question
when it is read (`data_rights.touched.closed_entries`, for runs `results.closed_runs`). Here
they are all named: a new table that keeps words beside a run, or a new module that reads one
of them for a person, fails until it asks or says why it need not."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import String, Text
from sqlalchemy.dialects.postgresql import JSONB

import oc8.models  # noqa: F401
from oc8.db.base import Base

_SRC = Path(__file__).resolve().parents[2] / "src" / "oc8"
#: Where what is stored is given to a person, or to the model that answers one.
_READERS = ("api", "channels", "workspace", "chat/context")

#: What asks, by the module it is in. Each of them ends at `closed_entries`.
_ASK = {
    "data_rights/touched.py": {"closed_entries", "sight", "seen_entries"},
    "data_rights/results.py": {
        "closed_runs",
        "closed_flows",
        "hidden_runs",
        "hidden_among",
        "readable_runs",
        "tasks_hidden",
        "stages_hidden",
        "flow_hidden",
        "flow_start_hidden",
        "notes_seen_by",
    },
    "data_rights/pins.py": {"closed_duties"},
    "approvals/content.py": {
        "closed_cards",
        "kept_from",
        "withheld_from",
        "hidden_of_told",
        "hidden_cards",
    },
    "channels/replies.py": {"classification_of"},
    "chat/told.py": {"told_to", "hidden_messages"},
    "copilot/builder.py": {"closed_proposals", "is_blocked"},
    "copilot/notes.py": {"hidden_notes"},
    "learning/rule_suggestions.py": {"visible_to"},
    "api/v1/_serializers.py": {"resolve_approval_names"},
}
_ASKING = frozenset().union(*_ASK.values())

#: The tables that keep words a run wrote or was told, and where they name it.
_HOLDERS = {
    "ActivityEvent": "run_id",
    "AgentBatchRow": "agent_run_id",
    "AgentRun": "itself",
    "AgentTestResult": "agent_run_id",
    "ApprovalRequest": "in its payload",
    "AuditEvent": "in its resource",
    "ChatMessage": "run_id",
    "Clarification": "run_id",
    "CopilotProposal": "run_id",
    "DataBoardBatch": "run_id",
    "FlowRun": "itself, and the runs of its stages",
    "Handoff": "flow_run_id",
    "MemberNotification": "run_id, or its subject",
    "MemoryRecord": "source_run_id",
    "Responsibility": "created_by_run_id, next_step_run_id",
    "RuleSuggestion": "the approvals it was drawn from",
    "RunInput": "run_id",
    "Task": "its runs",
    "Trigger": "written_by_run_id",
}
#: The tables with a run and a text column that keep no words of it.
_NO_WORDS = {
    "AgentBatch": "a person wrote it, the run started it",
    "ConversationMessage": "only the learning of an agent reads it, by the marks of its runs",
    "DataBoardRecord": "a dashboard shows it by the department's rights and holds no own login's",
    "RecordClaim": "which record is taken",
    "RunCancellation": "a kind out of a fixed list",
    "RunMessage": "a person's message to a run",
    "RunOutcome": "only the learning of an agent reads it",
    "RunStateTransition": "names of states",
    "WorldEvent": "the overview asks for itself (`world`), and holds no own login's",
    "WorldNote": "the overview asks for itself (`world`), and holds no own login's",
    "WorldTouch": "which record was touched",
}
#: The modules that touch a holder and show none of its words, by the holder.
_SHOWS_NONE = {
    ("api/llm_gateway.py", "AgentRun"): "a run asks for itself",
    ("api/mcp_gateway.py", "AgentRun"): "a run asks for itself",
    ("api/mcp_gateway.py", "Task"): "a run asks for itself",
    ("api/v1/internal_agent.py", "AgentRun"): "a run asks for itself",
    ("api/v1/internal_agent.py", "Task"): "a run asks for itself",
    ("api/v1/internal_agent.py", "Trigger"): "only what an agent may use",
    ("api/v1/_always_allow.py", "ApprovalRequest"): "which tool a rule would be for",
    ("api/v1/_chat_common.py", "AgentRun"): "is told by its callers what is hidden",
    ("api/v1/agents.py", "AgentRun"): "counts and states",
    ("api/v1/agents.py", "AuditEvent"): "who changed an agent's instructions",
    ("api/v1/kpis.py", "AuditEvent"): "counts",
    ("api/v1/boards.py", "DataBoardBatch"): "counts and dates",
    ("api/v1/flow_triggers.py", "Trigger"): "people write a flow's triggers",
    ("api/v1/triggers.py", "Trigger"): "a follow-up is none of them (`triggers.service`)",
    ("api/v1/webhooks.py", "FlowRun"): "starts one",
    ("api/v1/webhooks.py", "Trigger"): "starts one",
    ("api/v1/run_inputs.py", "AgentRun"): "whoever writes to a run at work",
    ("api/v1/run_inputs.py", "RunInput"): "what a person wrote to a run",
    ("channels/content.py", "ApprovalRequest"): "is given a notice that was asked for",
    ("workspace/members.py", "AuditEvent"): "who was given or lost a right",
    ("chat/context/sources.py", "ChatMessage"): "a person's own attachments",
}


def _functions(path: Path) -> dict[str, ast.AST]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _names(node: ast.AST) -> set[str]:
    return {
        one.id if isinstance(one, ast.Name) else one.attr
        for one in ast.walk(node)
        if isinstance(one, ast.Name | ast.Attribute)
    }


def _called(node: ast.AST) -> set[str]:
    return {
        one.func.id if isinstance(one.func, ast.Name) else one.func.attr
        for one in ast.walk(node)
        if isinstance(one, ast.Call) and isinstance(one.func, ast.Name | ast.Attribute)
    }


@pytest.mark.parametrize(
    ("module", "function"), sorted((path, name) for path, names in _ASK.items() for name in names)
)
def test_what_asks_ends_at_the_one_question(module: str, function: str) -> None:
    """By way of its own module's helpers, or of another one that asks."""
    here = _functions(_SRC / module)
    assert function in here, f"{module} has no {function} any more"
    if function == "closed_entries":
        assert "blocked_among" in _called(here[function])
        return
    seen, open_ = {function}, [function]
    while open_:
        called = _names(here[open_.pop()])
        if called & (_ASKING - {function}):
            return
        more = (called & here.keys()) - seen
        seen |= more
        open_ += more
    pytest.fail(f"{module}: {function} does not ask whether a system is blocked")


def test_every_table_with_the_words_of_a_run_is_named() -> None:
    found = set()
    for mapper in Base.registry.mappers:
        columns = mapper.local_table.columns
        if any(re.search(r"(^|_)run_id$", column.name) for column in columns) and any(
            isinstance(column.type, Text | String | JSONB) for column in columns
        ):
            found.add(mapper.class_.__name__)
    assert not found - _HOLDERS.keys() - _NO_WORDS.keys(), "keeps words beside a run: name it"
    assert not _NO_WORDS.keys() - found, "is gone, or names no run any more"
    assert _HOLDERS.keys() <= {mapper.class_.__name__ for mapper in Base.registry.mappers}


def _reads(text: str) -> Iterator[str]:
    """The holders it names, as `m.X` or imported from the models."""
    nodes = list(ast.walk(ast.parse(text)))
    names = {
        node.attr
        for node in nodes
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in ("m", "models")
    } | {
        one.name
        for node in nodes
        if isinstance(node, ast.ImportFrom) and "models" in (node.module or "")
        for one in node.names
    }
    return (holder for holder in _HOLDERS if holder in names)


def _unasked(module: str, text: str) -> list[str]:
    if _called(ast.parse(text)) & _ASKING:
        return []
    return [one for one in _reads(text) if (module, one) not in _SHOWS_NONE]


def test_every_module_that_reads_them_asks() -> None:
    found = {}
    for path in (path for root in _READERS for path in sorted((_SRC / root).rglob("*.py"))):
        module = path.relative_to(_SRC).as_posix()
        if left := _unasked(module, path.read_text(encoding="utf-8")):
            found[module] = left
    assert not found, (
        "These read the words of runs and never ask whether a system they come from is blocked "
        "(`data_rights.results.closed_runs`)"
    )


def test_every_exception_is_still_one() -> None:
    for module, holder in _SHOWS_NONE:
        text = (_SRC / module).read_text(encoding="utf-8")
        assert holder in set(_reads(text)), (module, holder)
        assert not _called(ast.parse(text)) & _ASKING, f"{module} asks: take it off the list"


def test_the_guard_sees_a_reader_that_does_not_ask() -> None:
    reads = "async def f(db):\n    return (await db.get(m.CopilotProposal, 1)).result\n"
    assert _unasked("api/v1/new.py", reads) == ["CopilotProposal"]
    asks = reads + "async def g(db, p):\n    return await is_blocked(db, p)\n"
    assert _unasked("api/v1/new.py", asks) == []
