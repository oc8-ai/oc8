"""What the backup leaves out so that nobody reads a colleague's conversation
with Oscar in it: an archive is readable, and whoever may export one is not
the person who had the chat (`oc8.copilot.privacy`).

Decided by the agent, as there, never by who owns the chat: one whose chat was
deleted, or that names nobody, stays out as well. Every exported table is
either in `RULES` (some or all of its rows stay out) or in `KEPT`, with the
reason; `tests/backup/test_oscar_chats_stay_out.py` fails for one in neither.
In doubt a row stays out.

What Oscar handed to another agent is that agent's work and stays in. Where
such a row names a chat, run or task that stayed out, the id goes and the row
stays (`without_oscars_ids`).

Only the export asks here. A restore takes an archive as it is, so one from
before this rule brings its chats with Oscar back.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Set
from dataclasses import dataclass, field
from typing import Any, Final

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    Table,
    and_,
    cast,
    false,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.backup.tables import table_by_name
from oc8.copilot.privacy import oscar_agent_ids

#: The manifest's "excluded" entry for all of this.
OSCAR_CHATS: Final = "oscar_chats"

#: A `Rule` target: the tenant Assistant itself, whose own row stays in.
OSCAR: Final = "oscar"

#: What a JSON value says instead of an id that stayed out. Not a removed key:
#: a run's `chat_session_id` or `followup` also limits who sees it and what it
#: may do, and an id that leads nowhere is what a deleted chat leaves behind.
_NOBODY: Final = str(uuid.UUID(int=0))


@dataclass(frozen=True)
class Rule:
    #: Columns naming a row of the target table: the row stays out with it.
    omit: Mapping[str, str] = field(default_factory=dict)
    #: The same, but the row is ordinary: it stays, the reference is emptied.
    clear: Mapping[str, str] = field(default_factory=dict)
    #: Rows that stay out for another reason.
    extra: Callable[[Table, uuid.UUID], ColumnElement[bool]] | None = None
    #: UUID columns that name nothing outside the row's own chat, or that
    #: `extra` reads.
    within: tuple[str, ...] = ()


def _all_rows(_table: Table, _tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return true()


def _ids_as_text(name: str, tenant_id: uuid.UUID, prefix: str = "") -> Select[tuple[str]]:
    ids = _ids(name, tenant_id).subquery()
    return select(func.concat(prefix, cast(ids.c.id, String)))


def _of_a_chat(chat: ColumnElement[str], tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """`chat`, a chat's id as text, is one with Oscar -- or names a chat that
    was deleted: whose it was cannot be told any more, so it counts as his."""
    session = table_by_name("chat_session")
    kept = select(cast(session.c.id, String)).where(
        session.c.tenant_id == tenant_id, ~_stays_out("chat_session", tenant_id)
    )
    return and_(chat.is_not(None), chat.not_in(kept.correlate(None)))


def _raised_in_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """A card names its run, and a direct-access one its chat, in the payload."""
    payload = table.c.payload
    return or_(
        payload["run_id"].astext.in_(_ids_as_text("agent_run", tenant_id)),
        payload["direct_access"]["session_id"].astext.in_(_ids_as_text("chat_session", tenant_id)),
    )


def _file_of_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    of_chat = or_(
        table.c.owner_id.in_(_ids("chat_session", tenant_id)),
        table.c.owner_id.in_(_ids("chat_message", tenant_id)),
    )
    return or_(
        and_(table.c.owner_type == "chat_message", of_chat),
        and_(table.c.owner_type == "agent_run", table.c.owner_id.in_(_ids("agent_run", tenant_id))),
    )


def _chat_files_source(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    chat: ColumnElement[str] = table.c.config["chat_session_id"].astext
    return _of_a_chat(chat, tenant_id)


def _chat_files_index(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    return _of_a_chat(cast(table.c.chat_session_id, String), tenant_id)


def _note_of_oscars(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    store = table_by_name("memory_store")
    return table.c.store_id.in_(
        select(store.c.id).where(
            store.c.tenant_id == tenant_id, store.c.owner_id.in_(oscar_agent_ids())
        )
    )


def _issued_in_a_chat(table: Table, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """`records.registry.link_scope` spells what a link was issued in."""
    scope = table.c.scope
    return or_(
        and_(scope.startswith("chat:"), _of_a_chat(func.substr(scope, 6), tenant_id)),
        table.c.scope.in_(_ids_as_text("task", tenant_id, "task:")),
        table.c.scope.in_(_ids_as_text("agent_run", tenant_id, "run:")),
    )


_OF_A_RUN = Rule(omit={"run_id": "agent_run"})
_OF_OSCARS = Rule(omit={"agent_id": OSCAR})

RULES: Final[Mapping[str, Rule]] = {
    # The conversation.
    "chat_session": Rule(
        omit={"agent_id": OSCAR}, clear={"task_id": "task"}, within=("current_leaf_id",)
    ),
    "chat_message": Rule(
        omit={"session_id": "chat_session"},
        clear={"run_id": "agent_run"},
        within=("reply_to_id", "parent_id"),
    ),
    "chat_checkpoint": Rule(omit={"session_id": "chat_session"}, within=("upto_message_id",)),
    "file_attachment": Rule(
        clear={"indexed_from_id": "file_attachment"}, extra=_file_of_a_chat, within=("owner_id",)
    ),
    # A chat's own search index over its files. It outlives the chat as
    # tombstones, which still name the files.
    "knowledge_base": Rule(extra=_chat_files_index, within=("chat_session_id",)),
    "data_source": Rule(extra=_chat_files_source),
    "kb_chunk": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    "kb_document_access": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    "knowledge_grant": Rule(omit={"kb_id": "knowledge_base"}),
    "ingestion_job": Rule(omit={"kb_id": "knowledge_base", "data_source_id": "data_source"}),
    # Oscar's runs and what they left. A run of another agent he handed work
    # to is that agent's.
    "agent_run": Rule(omit={"agent_id": OSCAR}, clear={"task_id": "task"}),
    "run_cancellation": _OF_A_RUN,
    "run_input": _OF_A_RUN,
    "run_message": _OF_A_RUN,
    "run_state_transition": _OF_A_RUN,
    "run_outcome": Rule(
        omit={"run_id": "agent_run", "agent_id": OSCAR}, clear={"lesson_record_id": "memory_record"}
    ),
    "clarification": Rule(omit={"run_id": "agent_run", "agent_id": OSCAR}),
    "record_claim": Rule(omit={"run_id": "agent_run", "agent_id": OSCAR}),
    "record_link": Rule(extra=_issued_in_a_chat),
    "conversation_messages": _OF_A_RUN,
    "activity_event": _OF_OSCARS,
    # A chat's task has the first message as its title.
    "task": Rule(omit={"assigned_agent_id": OSCAR}, clear={"parent_task_id": "task"}),
    "tool_invocation": Rule(omit={"task_id": "task"}),
    "handoff": Rule(omit={"source_task_id": "task"}, clear={"target_task_id": "task"}),
    # Cards he raised, and what was granted or learned from them. An allow
    # rule of his names the web host a chat asked for.
    "approval_request": Rule(omit={"agent_id": OSCAR, "task_id": "task"}, extra=_raised_in_a_chat),
    "direct_access_grant": Rule(
        omit={"chat_session_id": "chat_session", "approval_id": "approval_request"}
    ),
    "tool_allow_rule": Rule(
        omit={"agent_id": OSCAR, "created_from_approval_id": "approval_request"}
    ),
    "agent_rule_signal": Rule(omit={"agent_id": OSCAR, "approval_id": "approval_request"}),
    "agent_rule_suggestion": _OF_OSCARS,
    # What he keeps for a member: notes, lessons, responsibilities and their
    # follow-ups, proposals. The last two exist for him only.
    "memory_record": Rule(
        omit={"written_by": OSCAR, "source_run_id": "agent_run"},
        extra=_note_of_oscars,
        within=("store_id",),
    ),
    "responsibility": Rule(
        omit={"chat_session_id": "chat_session"},
        extra=_all_rows,
        within=("last_report_run_id", "created_by_run_id"),
    ),
    "trigger": Rule(
        omit={
            "agent_id": OSCAR,
            "chat_session_id": "chat_session",
            "responsibility_id": "responsibility",
        }
    ),
    "copilot_proposal": Rule(extra=_all_rows, within=("session_id",)),
    "copilot_operation": Rule(omit={"proposal_id": "copilot_proposal"}, extra=_all_rows),
    # A test case made from a chat message quotes it.
    "agent_test_case": Rule(omit={"agent_id": OSCAR, "source_message_id": "chat_message"}),
    "agent_test_suite_run": _OF_OSCARS,
    "agent_test_result": Rule(
        omit={
            "suite_run_id": "agent_test_suite_run",
            "case_id": "agent_test_case",
            "agent_run_id": "agent_run",
        }
    ),
    "agent_batch": _OF_OSCARS,
    "agent_batch_row": Rule(omit={"batch_id": "agent_batch", "agent_run_id": "agent_run"}),
    # Rows a run wrote to a board. Oscar has no tool for it.
    "data_board_batch": _OF_A_RUN,
    "data_board_record": Rule(omit={"run_id": "agent_run", "batch_id": "data_board_batch"}),
}

_AGENT_SETTING = "an agent's configuration, Oscar's included"
_ACCESS = "accounts, roles and access"
_SYSTEMS = "connected systems and their settings"
_COMPANY = "the company's own configuration"
_BOARD = "a board's definition and sharing; no chat writes here"
_SKILL = "a skill: company content"
_FIGURES = "limits and figures, no text of a conversation"
_VIEW = "a person's own view settings"

#: Exported whole, and why no row can hold what was said to Oscar.
KEPT: Final[Mapping[str, str]] = {
    "agent": "agents and their settings; Oscar's own row stays, a restore needs him",
    "agent_data_release": _AGENT_SETTING,
    "agent_guardrail_legacy": _AGENT_SETTING,
    "agent_guardrail_rule_status": _AGENT_SETTING,
    "agent_tool_access": _AGENT_SETTING,
    "agent_version": _AGENT_SETTING,
    "guardrail_modify_legacy": _AGENT_SETTING,
    "memory_store": "names whose store it is; the notes are memory_record",
    "copilot_profile": "Oscar's look and whether he is paused, per member",
    "copilot_member_skill": "an instruction a member wrote in their settings, not in a chat",
    "copilot_member_skill_choice": "which skills a member chose",
    "chat_project": "a member's named folder and its instructions, written by hand",
    "api_key": _ACCESS,
    "approval_channel_binding": _ACCESS,
    "org_member": _ACCESS,
    "org_member_department": _ACCESS,
    "permission": _ACCESS,
    "role": _ACCESS,
    "role_permission": _ACCESS,
    "second_factor": _ACCESS,
    "totp_credential": _ACCESS,
    "capa": _SYSTEMS,
    "capa_installation": _SYSTEMS,
    "capa_version": _SYSTEMS,
    "channel_poll_cursor": _SYSTEMS,
    "component_grant": _SYSTEMS,
    "credential": _SYSTEMS,
    "credential_agent": _SYSTEMS,
    "credential_department": _SYSTEMS,
    "integration": _SYSTEMS,
    "mcp_connection": _SYSTEMS,
    "model_config": _SYSTEMS,
    "oauth_connection": _SYSTEMS,
    "contract_binding": _COMPANY,
    "data_area_release": _COMPANY,
    "department": _COMPANY,
    "flow": _COMPANY,
    "flow_run": "a flow's own run; Oscar is no stage of one (`collab.flow_agent_stage`)",
    "flow_version": _COMPANY,
    "handoff_type": _COMPANY,
    "imported_skill_file": _SKILL,
    "skill": _SKILL,
    "skill_assignment": _SKILL,
    "skill_version": _SKILL,
    "data_board": _BOARD,
    "data_board_share": _BOARD,
    "data_board_spec_version": _BOARD,
    "budget": _FIGURES,
    "model_cost_reconciliation": _FIGURES,
    "provider_budget": _FIGURES,
    "dashboard_preset": _VIEW,
    "member_dashboard_layout": _VIEW,
    "member_notification_setting": _VIEW,
}


def _stays_out(name: str, tenant_id: uuid.UUID) -> ColumnElement[bool]:
    """The rows of `name` that stay out; never NULL, so safely negatable."""
    rule = RULES[name]
    table = table_by_name(name)
    terms: list[ColumnElement[bool]] = [
        table.c[column].in_(oscar_agent_ids() if target == OSCAR else _ids(target, tenant_id))
        for column, target in rule.omit.items()
    ]
    if rule.extra is not None:
        terms.append(rule.extra(table, tenant_id))
    return func.coalesce(or_(*terms), false())


def _ids(name: str, tenant_id: uuid.UUID) -> Select[tuple[uuid.UUID]]:
    # An alias-free nested select: each level names another table, and a table
    # a level shares with its parent is not correlated with it.
    table = table_by_name(name)
    return (
        select(table.c.id)
        .where(table.c.tenant_id == tenant_id, _stays_out(name, tenant_id))
        .correlate(None)
    )


def not_oscars(name: str, tenant_id: uuid.UUID) -> list[ColumnElement[bool]]:
    """The extra WHERE that keeps Oscar's rows out of `name`'s. Asked in the
    very query that reads the rows, not by ids collected before: a message
    written while the export runs stays out too."""
    return [~_stays_out(name, tenant_id)] if name in RULES else []


async def omitted_ids(db: AsyncSession, *, tenant_id: uuid.UUID) -> frozenset[str]:
    """The id of every row that stays out, for `without_oscars_ids`."""
    out: set[str] = set()
    for name in RULES:
        out.update(str(i) for i in await db.scalars(_ids(name, tenant_id)))
    return frozenset(out)


def without_oscars_ids(table: Table, row: Mapping[str, Any], omitted: Set[str]) -> dict[str, Any]:
    """`row`, which stays in, naming nothing that stayed out."""
    rule = RULES.get(table.name)
    clean = dict(row)
    for column in rule.clear if rule else ():
        if str(clean[column]) in omitted:
            clean[column] = None
    for col in table.columns:
        if isinstance(col.type, JSONB):
            clean[col.name] = _scrubbed(clean[col.name], omitted)
    return clean


def _scrubbed(value: Any, omitted: Set[str]) -> Any:
    if isinstance(value, str):
        return _NOBODY if value in omitted else value
    if isinstance(value, dict):
        return {k: _scrubbed(v, omitted) for k, v in value.items()}
    if isinstance(value, list):
        # A pin or a source in a list goes whole: its label quotes the chat.
        return [_scrubbed(v, omitted) for v in value if not _names_omitted(v, omitted)]
    return value


def _names_omitted(item: Any, omitted: Set[str]) -> bool:
    named = item.get("id") if isinstance(item, dict) else item
    return isinstance(named, str) and named in omitted
