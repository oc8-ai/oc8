"""Agent execution loop (tech-spec §8.3).

trigger -> assemble context -> LLM complete (via Model Router) -> for each tool
call: PEP authorize -> invoke MCP tool -> feed result back -> repeat until the
model stops. Every tool call is audited; token usage is metered; a threshold
breach raises a HITL approval and suspends the run.

Shared stages (authorisation, record guards, result shaping, completion
gating) live in `oc8.agent.harness`; this module is the in-process driver of
that pipeline, `api/v1/internal_agent.py` the isolated one.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent import cache_flow, mcp_warm, view_images
from oc8.agent.bulk_calls import (
    changed_records,
    counted_limits,
    describe_call,
    names_a_record,
    record_identities,
    stands_for,
    the_record,
)
from oc8.agent.claims import give_back_created, pending_claims
from oc8.agent.control_tools import (
    CONTROL_TOOL_NAMES,
    ENTER_AGENT_MODE,
    FIND_TOOLS,
    MAX_DELEGATION_DEPTH,  # re-exported for tests/coding/test_engine_delegation.py
    MEMORY_WRITE,
    READ_RESOURCE,
    ControlOutcome,
    audit_edition_call,
    audited_decision,
    class_of_run,
    execute_control_tool,
    fetch_url_offered,
    has_readable_context,
    has_released_knowledge,
    offered_tools,
    submit_result_tool,
    web_call_refusal,
    web_consent_now,
)
from oc8.agent.elicitation import ElicitationNeeded, arguments_with_answer
from oc8.agent.harness import GateVerdict, Harness, resolve_caps
from oc8.agent.harness.calls import (
    call_sig as _call_sig,  # re-exported for mcp_gateway.py and older tests
)
from oc8.agent.harness.calls import unique_call_ids
from oc8.agent.harness.procedures import (
    newly_satisfied_lines,
    procedure_haystack,
    satisfied_ids,
)
from oc8.agent.harness.prompts import compaction_instruction
from oc8.agent.harness.retrieval import select_completion_tools
from oc8.agent.harness.stages.a_compaction import (
    already_compacted_this_step,
    prompt_token_fallback,
    rebuild_transcript,
    should_compact,
)
from oc8.agent.harness.stages.a_masking import mask_observations
from oc8.agent.harness.stages.b_approval import strip_justification
from oc8.agent.harness.stages.b_authorize import NO_RECORD_VALUES, is_core_call, mode_withholds
from oc8.agent.harness.stages.b_authorize import (
    authorize as _authorize,  # re-exported for mcp_gateway.py and older tests
)
from oc8.agent.harness.stages.b_blast_radius import check_blast_radius
from oc8.agent.harness.stages.b_claims import claim_write
from oc8.agent.harness.stages.b_clarify import (
    apply_clarification,
    clarification_prompt,
    parse_clarification,
    should_clarify,
)
from oc8.agent.harness.stages.b_direct_access import (
    NO_DIRECT_ACCESS,
    DirectAccessView,
    direct_limits,
    offers_direct,
)
from oc8.agent.harness.stages.b_idempotency import record_for, replay_for
from oc8.agent.harness.stages.b_outward import check_outward, remember_outward
from oc8.agent.harness.stages.b_read_before_write import note_accesses
from oc8.agent.harness.stages.b_risk_tier import RiskTier, card_tier, classify_tier
from oc8.agent.harness.stages.b_usage_limit import (
    record_limit_refusal,
    reserve_usage,
    usage_full,
    usage_limit_reason,
)
from oc8.agent.harness.stages.b_web_access import RUN_CONTEXT_KEY as WEB_SCOPES_CONTEXT_KEY
from oc8.agent.harness.stages.b_web_access import WEB_TOOLS
from oc8.agent.harness.stages.c_errors import ToolError, classify_exception
from oc8.agent.harness.stages.c_ledger import (
    ledger_fingerprint,
    record_decision,
    record_file,
    record_outward,
    record_tool,
    render_ledger_block,
)
from oc8.agent.harness.stages.c_reminders import track_repeat_tool_call
from oc8.agent.harness.stages.c_spill import persist_spill
from oc8.agent.harness.step_timing import (
    finish_step,
    note_model,
    note_prepare,
    note_reasoning,
    note_tools,
    note_usage,
    start_step,
)
from oc8.agent.harness.wrap_up import (
    abandoned_model,
    abandoned_usage,
    fallback_terms,
    given_up_step,
    is_empty_step,
    is_followup,
    no_answer,
    route_terms,
    step_limit_wrap_up_applies,
    wrap_up_applies,
    wrap_up_messages,
    wrap_up_reply,
)
from oc8.agent.http_tools import resolve_http_login
from oc8.agent.mcp_auth import McpAuth as _McpAuth
from oc8.agent.mcp_auth import declared_recipient_fields as _declared_recipient_fields
from oc8.agent.mcp_auth import mcp_auth as _mcp_auth
from oc8.agent.mcp_client import open_tool_session, resolve_auth_header
from oc8.agent.mcp_env import resolve_mcp_env
from oc8.agent.mcp_pool import changed_nothing, never_reached_the_tool
from oc8.agent.mcp_requirements import wrap_with_requirements
from oc8.agent.offering import (
    allowed_connections_for_skills,
    connection_by_tool,
    unavailable_sentence,
)
from oc8.agent.outward import outward_target
from oc8.agent.preamble import Resume, build_run_preamble
from oc8.agent.rehearsal import (
    Simulated,
    changing_call,
    decide_dispatch,
    human_wait,
    is_rehearsal,
)
from oc8.agent.rehearsal import mark as mark_simulated
from oc8.agent.result_request import result_request_of
from oc8.agent.run_files import (
    FileReferenceError,
    RunFiles,
    bind_run_files,
    current_run_files,
    decode_file_paths,
    file_ids_of,
    pin_and_check_file_arguments,
)
from oc8.agent.run_limits import stop_reason
from oc8.agent.tool_notes import apply_tool_notes
from oc8.agent.tool_routing import RoutedToolset, is_nobodys, may_be_of
from oc8.agents.versioning import pinned_model_config_id, resolve_version
from oc8.approvals import DERIVE, publish_created, raise_approval
from oc8.approvals.changed_system import SYSTEM_CHANGED_TEXT, told_of_changed_system
from oc8.audit import append_event
from oc8.audit.tool_calls import audit_tool_result, kept_arguments, run_link, told_arguments
from oc8.authz.pdp import (
    NOT_THIS_CONNECTION,
    Decision,
    Effect,
    UsageLimit,
    required_right,
    usage_limits_for,
)
from oc8.capas.claude_hooks import dispatch_claude_event
from oc8.capas.claude_hooks.context import (
    base_payload,
    session_start,
    tool_event,
    tool_result,
    user_prompt_submit,
)
from oc8.capas.claude_hooks.context import (
    task_created as claude_task_created,
)
from oc8.capas.claude_hooks.runner import DispatchResult, has_claude_hook
from oc8.chat.modes import AGENT, mode_from_context
from oc8.chat.replay import chat_replay_of, prompt_cache_key
from oc8.chat.temporary import NO_MEMORY_REFUSAL, in_temporary_chat
from oc8.coding.tools import CODING_FRAME_KEY, CODING_TOOL_RIGHTS, Toolset
from oc8.config import get_settings
from oc8.connections.access import (
    ConnectionRequired,
    LoginStands,
    blocked_login,
    own_login_gone,
)
from oc8.connections.causal import rights_chat_door, rights_door
from oc8.connections.read_only import ReadOnlyBridge
from oc8.connections.runtime_env import (
    clear_connection_required,
    clear_tool_notice,
    integration_connections,
    login_now,
    record_tool_notice,
    require_enabled,
    require_usable_login,
    run_mcp_env,
)
from oc8.connections.tool_connection import disconnected_since, note_connected, replacement_of
from oc8.connections.tool_denied import record_tool_denied, tool_denied
from oc8.connections.usable import direct_connection, serves_own_login
from oc8.conversations.outbound import MESSAGE_ID_KEY, message_id_of, record_outbound_call
from oc8.copilot.notes import member_behind_run_task
from oc8.data_rights.asker import record_text_author, resolve_asker
from oc8.data_rights.decide import (
    DATA_RIGHTS,
    DataCheck,
    Reader,
    SessionLogin,
    apply_check,
    check_data,
    login_key,
    lookups_allowed,
    no_access_text,
    no_connection,
    open_login,
    still_stored,
    stored_reader,
)
from oc8.data_rights.touched import inherit_from_files
from oc8.edition.tools import EditionOffer, edition_offer
from oc8.guardrails import lookup as guardrail_lookup
from oc8.guardrails import runtime as guardrail_runtime
from oc8.guardrails.card_rule import card_guardrail
from oc8.guardrails.compare import FieldValue
from oc8.hooks.bus import dispatch_filter
from oc8.hooks.executor import InProcessExecutor
from oc8.hooks.types import HookCtx
from oc8.memory.router import NOT_OF_ONES_OWN, keeps_nothing_of, write_memory
from oc8.metering import check_budget, record_usage, trigger_budget_hard_stop
from oc8.metering.usage import usage_member_id
from oc8.modelrouter import (
    NeutralMessage,
    NeutralTool,
    ToolCall,
    get_model_router,
    locality_for_provider,
    stream_completion_with_fallback,
)
from oc8.modelrouter.accumulate import StreamTiming, accumulate_stream
from oc8.modelrouter.auto_router import (
    AutoRouterError,
    auto_locality,
    cascade_should_escalate,
    cascade_verify_enabled,
    escalate_auto_router,
    is_auto_config,
    record_preference_label,
    remember_agent_route,
    resolve_auto_config,
)
from oc8.modelrouter.keys import resolve_model_base_url
from oc8.modelrouter.sampling import (
    budget_exhausted_message,
    bumped_for_length_retry,
    refusal_message,
    resolve_params,
    truncated_without_answer,
)
from oc8.modelrouter.streaming import StreamEndedEarly
from oc8.modelrouter.trim import overflow_tokens
from oc8.modelrouter.types import ImagePart, ModelParams, with_prompt_cache_key
from oc8.models.ops import REHEARSAL_TASK_KEY
from oc8.observability import get_tracer, record_budget_exceeded, record_tool_call
from oc8.previews.card import held_file_terms
from oc8.realtime.emit import (
    note_focus,
    publish_run_content,
    publish_run_reasoning_delta,
    publish_run_step_timing,
    publish_run_token_delta,
    publish_run_tool_call,
    record_activity,
)
from oc8.records.approvals import note_approved_result
from oc8.records.links import (
    LinkContext,
    enrich_and_remember,
    link_context,
    link_for,
    related_links,
)
from oc8.records.registry import link_scope
from oc8.records.sources import number_records, without_sources
from oc8.records.vetting import vet_answer_links
from oc8.runtime.agent_status import settle_agent_status
from oc8.runtime.approval_resume import (
    HELD_ON_ACCOUNT,
    HELD_ON_LOGIN,
    UNRESOLVED,
    CallTarget,
    Decisions,
    HeldCall,
    claim_approval,
    drop_used,
    rejection_text,
    runs_as_asked,
    told_why,
    waits_as_asked,
)
from oc8.runtime.ended import ENDED_REASON_KEY, STEP_LIMIT, STEP_LIMIT_OUTPUT
from oc8.runtime.person import as_asked
from oc8.runtime.run_context import (
    append_tool_call,
    merge_context,
    write_back_context,
)
from oc8.runtime.step_record import CHANGED_NOTHING_KEY, call_state_for, step_timing_dto
from oc8.runtime.supervision_hook import maybe_checkpoint, maybe_create_anchor
from oc8.skills.runtime import (
    LoadedSkill,
    instruction_block,
)
from oc8.storage import s3
from oc8.world import overview as overviews
from oc8.world import touches

# mypy's no_implicit_reexport (strict mode) otherwise treats these three
# renamed re-exports as private to this module; mcp_gateway.py and
# tests/coding/test_engine_delegation.py import them from here directly.
__all__ = [
    "MAX_DELEGATION_DEPTH",
    "_authorize",
    "_call_sig",
]

logger = logging.getLogger(__name__)
#: The clock a model call's wait is measured with; a module name so a test can
#: move it instead of waiting.
_clock = time.monotonic


def _active_procedures(
    skills: list[LoadedSkill],
) -> list[tuple[str, str, tuple]]:
    return [
        (s.definition.slug or s.tool_name, s.name, s.definition.steps)
        for s in skills
        if s.definition.steps
    ]


def _procedure_texts(skills: list[LoadedSkill]) -> list[str]:
    return [procedure_haystack(s.definition.steps) for s in skills if s.definition.steps]


def _satisfied_map(
    procedures: list[tuple[str, str, tuple]],
    harness: Harness,
) -> dict[str, frozenset[str]]:
    return {
        slug: satisfied_ids(steps, harness.state.ledger, harness.state.procedure.get(slug))
        for slug, _name, steps in procedures
    }


def _instruction_for(skill: LoadedSkill, harness: Harness) -> str:
    if not skill.definition.steps:
        return instruction_block(skill)
    slug = skill.definition.slug or skill.tool_name
    done = satisfied_ids(
        skill.definition.steps,
        harness.state.ledger,
        harness.state.procedure.get(slug),
    )
    return instruction_block(skill, done)


def _max_steps(definition: dict[str, Any] | None, *, chat_assistant: bool = False) -> int:
    """Step budget for a run: an agent plugin may raise it per agent for longer,
    multi-record workflows; otherwise the framework setting applies -- the
    smaller `assistant_chat_max_steps` for the tenant Assistant's chat turns
    (`chat_assistant`, see `is_assistant_chat_turn`).

    Takes the run's PINNED definition (`resolve_version(...)["definition"]`),
    not the agent row, so every runtime bounds a run by the budget of the
    version it started with."""
    override = (definition or {}).get("max_steps")
    if isinstance(override, int) and override > 0:
        return override
    if chat_assistant:
        return max(1, get_settings().assistant_chat_max_steps)
    return max(1, get_settings().agent_max_steps)


def is_assistant_chat_turn(agent: m.Agent, run: m.AgentRun | None) -> bool:
    """The tenant Assistant answering a person in a chat -- a turn, or its
    wake-up after a delegation or an approval: the run the chat step budget
    applies to. Its delegated sub-runs are not chat turns, and a follow-up
    (`context.followup`) is the Assistant's own errand: it keeps the
    framework budget."""
    return (
        bool(agent.is_tenant_assistant)
        and run is not None
        and run.source == "chat"
        and not is_followup(run.context)
    )


CancelCheck = Callable[[], Awaitable[bool]]
# Returns operator messages addressed to a running agent since the last poll.
InboxCheck = Callable[[], Awaitable[list[str]]]


#: What a call whose approval another request used meanwhile is told.
_APPROVAL_USED = (
    "the approval for this call was used by another request meanwhile; "
    "it did not run. Do not retry it."
)

#: Put before the error of an oc8 tool that ran on an approval: it is spent, and
#: what failed may have acted first. At the start, which is all the record keeps.
_APPROVAL_SPENT = (
    "this call failed, and the approval given for it is used up; another try may need a new "
    "one. Check first whether it took effect. Reason: "
)


@dataclass
class RunResult:
    task_id: uuid.UUID
    agent_id: uuid.UUID
    status: str  # done | waiting_for_approval | waiting_for_input | failed | budget_exceeded
    output: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    steps: int = 0
    # AgentRun rows this run created (via delegate_task, §7) that the caller
    # must PUBLISH after committing. run_agent must never publish them itself:
    # it holds a transaction whose tenant binding is transaction-local, and the
    # worker could read a run whose row isn't durably visible yet.
    pending_runs: list[uuid.UUID] = field(default_factory=list)
    # Every render_component call this run made, in call order -- see the
    # accumulator's own comment in run_agent for why this must be durable.
    rendered_components: list[dict[str, Any]] = field(default_factory=list)
    # The agent's current to-do list (todo_write), whole-list-replace: this is
    # the LATEST call's list, not a log of every call. Empty means the tool was
    # never called this run, not that every item finished.
    todos: list[dict[str, str]] = field(default_factory=list)
    # One latency record per model step (see harness.step_timing). Empty on
    # runs that never entered the step loop (e.g. budget gate).
    step_timings: list[dict[str, Any]] = field(default_factory=list)
    # A structured ask_user's validated questions (`oc8.chat.questions`), for
    # the executor to park beside the readable `output`. None for a plain ask
    # and for every other status.
    pending_questions: list[dict[str, Any]] | None = None
    # True once this leg read restricted data (`_mark_restricted`). The executor
    # ORs it over the run's legs into `run.context["contains_restricted"]`.
    contains_restricted: bool = False
    # The window and the model this leg ended on, for the chat checkpoint
    # (`oc8.chat.checkpoint`): the executor writes them into the run context.
    # None when the leg never resolved a model (e.g. the budget gate).
    context_window_tokens: int | None = None
    model: str | None = None


def _json_chunks(text: str) -> list[str]:
    """Yield balanced [...] / {...} substrings from free text."""
    chunks: list[str] = []
    opens = {"[": "]", "{": "}"}
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in opens:
            depth = 0
            for j in range(i, len(text)):
                if text[j] in opens:
                    depth += 1
                elif text[j] in opens.values():
                    depth -= 1
                    if depth == 0:
                        chunks.append(text[i : j + 1])
                        i = j
                        break
        i += 1
    return chunks


def _salvage_tool_calls(text: str, tools: list[NeutralTool]) -> list[ToolCall]:
    """Weak tool-calling models sometimes write the call as JSON text instead of
    emitting a real tool call. Recover those so the run still executes."""
    names = {t.name for t in tools}
    if not names:
        return []
    calls: list[ToolCall] = []
    for chunk in _json_chunks(text):
        try:
            data = json.loads(chunk)
        except (ValueError, TypeError):
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict) or item.get("name") not in names:
                continue
            args = item.get("arguments") or item.get("parameters") or {}
            if isinstance(args, dict):
                calls.append(
                    ToolCall(id=f"salvaged_{len(calls)}", name=item["name"], arguments=args)
                )
    return calls


async def open_run_task(
    db: AsyncSession,
    *,
    agent: m.Agent,
    task_text: str,
    tenant_id: uuid.UUID,
    parent_task_id: uuid.UUID | None = None,
    delegation_depth: int = 0,
    resume_task_id: uuid.UUID | None = None,
    rehearsal: bool = False,
) -> m.Task:
    """Open the Task row a run works on, and flush it so it has an id.

    Every runtime must go through this: the task is what an approval, a
    delegation and the office view all hang off, so a run without one is a run
    whose approval can never be resolved back to it.

    A run that already has a task (``resume_task_id``) is RESUMING a suspended
    leg -- after an approval or a clarification -- and continues that same task
    rather than opening a second one. One suspend/resume cycle is one unit of
    work: opening a new task instead would strand the suspended one in
    waiting_for_approval forever (nothing ever revisits it), so every approval
    would leave a permanent ghost on the board, and the new task would be
    titled with the internal resume instruction rather than what was asked.
    """
    if resume_task_id is not None:
        resumed = await db.get(m.Task, resume_task_id)
        if resumed is not None:
            resumed.state = "in_progress"
            await db.flush()
            return resumed

    from oc8.agent.decision_followup import board_title

    task_fields: dict[str, Any] = {
        "department_id": agent.department_id,
        "assigned_agent_id": agent.id,
        "title": board_title(task_text),
        "state": "in_progress",
        "created_by": agent.id,
    }
    if not rehearsal:
        # A rehearsal fires no plugin hook, a filter included (see run_agent).
        task_fields = await dispatch_filter(
            HookCtx(tenant_id=tenant_id),
            "task.before_create",
            task_fields,
            executor_default=InProcessExecutor(),
        )
    task = m.Task(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        department_id=task_fields["department_id"],
        assigned_agent_id=task_fields["assigned_agent_id"],
        title=task_fields["title"],
        state=task_fields["state"],
        created_by=task_fields["created_by"],
        # Deliberately NOT routed through the `task.before_create` hook filter
        # above: delegation_depth is the loop bound, so a plugin must not be
        # able to reset it to 0 and defeat it.
        parent_task_id=parent_task_id,
        delegation_depth=delegation_depth,
        # Kept off every board and task list (`workspace.tasks.on_the_board`).
        payload={REHEARSAL_TASK_KEY: True} if rehearsal else {},
    )
    db.add(task)
    await db.flush()
    if rehearsal:
        # A rehearsal fires no plugin hook (see run_agent).
        return task
    await dispatch_claude_event(
        tenant_id,
        "TaskCreated",
        claude_task_created(
            title=task.title,
            tenant_id=tenant_id,
            agent_id=agent.id,
            task_id=task.id,
        ),
    )
    return task


async def _open_mcp_session(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    mcp_conn: m.McpConnection,
    run: m.AgentRun | None = None,
    record: bool = True,
    logins: dict[uuid.UUID, SessionLogin] | None = None,
) -> Any:
    """An unentered session. `logins` gets the login it is started with."""
    cfg = mcp_conn.config if isinstance(mcp_conn.config, dict) else {}
    # With a run, the run decides whose account the bridge gets
    # (connections/access.py); a missing one raises ConnectionRequired, which
    # the caller reports as this system being unavailable. The session serves
    # every call of the run, so it is audited once, for all tools ("*").
    if run is None:
        await require_enabled(db, mcp_conn)
        await require_usable_login(db, mcp_conn)
    launch = (
        await run_mcp_env(db, run=run, conn=mcp_conn, tool="*", record=record)
        if run is not None
        else None
    )
    if logins is not None and launch is not None:
        logins[mcp_conn.id] = await open_login(db, mcp_conn, launch.identity.login)
    env = (
        launch.env
        if launch is not None
        else await resolve_mcp_env(db, tenant_id=tenant_id, cfg=cfg, connection_name=mcp_conn.name)
    )
    if launch is not None and launch.right == "read":
        # The account was lent for reading only (a Copilot person whose
        # departments grant no modify): the session refuses every other call.
        return ReadOnlyBridge(await _open_tool_session_for(mcp_conn, cfg, env), mcp_conn)
    if launch is not None and launch.reusable and mcp_conn.transport in ("stdio", "http"):
        # Borrow a session kept warm from an earlier run instead of paying the
        # handshake again (mcp_warm). The identity is part of the fingerprint:
        # a person's warm session is never lent to another person, department
        # or right, even with a byte-identical environment.
        command, args = wrap_with_requirements(cfg.get("command", ""), cfg.get("args", []), cfg)
        fp = mcp_warm.fingerprint(
            transport=mcp_conn.transport,
            command=command,
            args=args,
            server_url=mcp_conn.server_url,
            headers=resolve_auth_header(cfg, env),
            env=env,
            on_behalf_of=str(launch.identity.on_behalf_of),
            department_id=str(launch.identity.department_id),
            right=str(launch.identity.right),
        )

        async def _factory() -> Any:
            return await _open_tool_session_for(mcp_conn, cfg, env)

        return mcp_warm.WarmLease(mcp_conn.id, fp, _factory)
    return await _open_tool_session_for(mcp_conn, cfg, env)


async def _ask_for_startup_accounts(
    db: AsyncSession,
    run: m.AgentRun | None,
    missing: list[ConnectionRequired],
    *,
    opened_any: bool,
) -> None:
    """Sessions are opened at the start of a run, before the model picks a
    tool, without asking for a missing account (E2E N3: an email-only run of
    an agent whose department also grants Microsoft 365 said "Connect now").
    It is asked for when the model reaches for it (`_ask_when_reached`), and
    right away when the run has nothing else to work with -- or when the
    login must be connected again: that one is broken, not merely unused.
    An administrator's configuration error nobody is asked about is noted on
    the run, as a listing notes it (`record_tool_notice`)."""
    if run is None or not missing or is_rehearsal(run):
        return
    expired = next((exc for exc in missing if exc.reason == "needs_reauth"), None)
    ask = expired or (None if opened_any else missing[0])
    if ask is not None:
        await merge_context(db, run, {"connection_required": ask.as_context()})
    for exc in missing:
        if exc.is_notice and exc is not ask:
            await record_tool_notice(db, run, exc, tool=exc.integration.tool_key)


async def _ask_after_idle_run(
    db: AsyncSession,
    run: m.AgentRun | None,
    unavailable: Sequence[Mapping[str, Any]],
    *,
    status: str,
    calls: Sequence[Mapping[str, Any]],
    output: str,
) -> None:
    """A finished run that TRIED and got nowhere asks for the missing
    account after all (review of rounds 7 and 8): every call it made failed
    or was refused, it searched for tools, or its answer names the missing
    connection. A plain chat turn, a run that got by on core tools, and a
    failed or interrupted run stay quiet -- "Connect now" on a "thanks" was
    the original complaint (E2E N3)."""
    if (
        run is None
        or status != "done"
        or (run.context or {}).get("connection_required")
        or is_rehearsal(run)
    ):
        return
    needed = [e for e in unavailable if isinstance(e.get("connection_required"), dict)]
    if not needed:
        return
    # Only when nothing worked: a run that got its work done may still
    # mention the connection it did without ("instead of Microsoft 365").
    succeeded = any(c.get("state") == "done" for c in calls)
    named = [] if succeeded else [e for e in needed if _names_connection(output, str(e["name"]))]
    tried = any(c.get("tool") == FIND_TOOLS.name for c in calls) or (
        bool(calls) and all(c.get("state") in ("failed", "denied") for c in calls)
    )
    pick = named[0] if named else needed[0] if tried else None
    if pick is not None:
        await merge_context(db, run, {"connection_required": pick["connection_required"]})


def _names_connection(text: str, name: str) -> bool:
    """Whether `text` names the connection as a word of its own: "Microsoft
    365" and "microsoft365" both name `microsoft365`, "digits" does not name
    `git`. The name's letter and digit runs may be written apart."""
    parts = re.findall(r"[a-z]+|[0-9]+", name.lower())
    if not parts:
        return False
    pattern = r"\b" + r"[\s_-]*".join(re.escape(p) for p in parts) + r"\b"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _startup_entry(name: str, exc: BaseException) -> dict[str, Any]:
    """One connection that offered no tools at startup, as the run keeps it:
    with the call to action to record should the model reach for it."""
    reason = " ".join(str(exc).split())[:200] or type(exc).__name__
    entry: dict[str, Any] = {"name": name, "reason": reason}
    if isinstance(exc, ConnectionRequired):
        entry["connection_required"] = exc.as_context()
    return entry


def _reaches(entry: Mapping[str, Any], tc: ToolCall) -> bool:
    """Whether this call reaches for the connection: a tool search naming
    it, or a call addressed to it (`<connection>__<tool>`)."""
    from oc8.agent.offering import named_by_find
    from oc8.agent.tool_routing import addresses_connection

    name = str(entry.get("name") or "")
    if not name:
        return False
    if tc.name == FIND_TOOLS.name:
        raw = tc.arguments.get("connection")
        connection = str(raw).strip() or None if raw is not None else None
        return bool(named_by_find([entry], str(tc.arguments.get("query", "")), connection))
    return addresses_connection(tc.name, name)


async def _ask_when_reached(
    db: AsyncSession,
    run: m.AgentRun | None,
    unavailable: Sequence[Mapping[str, Any]],
    tc: ToolCall,
) -> None:
    """The model reached for a connection whose account is missing: now the
    person is asked to connect it (review of N3). Once per run -- the first
    call to action stands."""
    if run is None or (run.context or {}).get("connection_required") or is_rehearsal(run):
        return
    for entry in unavailable:
        needed = entry.get("connection_required")
        if isinstance(needed, dict) and _reaches(entry, tc):
            await merge_context(db, run, {"connection_required": needed})
            return


async def _open_tool_session_for(
    mcp_conn: m.McpConnection, cfg: dict[str, Any], env: dict[str, str]
) -> Any:
    headers = resolve_auth_header(cfg, env)
    if mcp_conn.transport == "manual_http":
        return await open_tool_session(
            transport="manual_http",
            server_url=mcp_conn.server_url,
            http_tools=list(cfg.get("http_tools", [])),
            login=resolve_http_login(cfg, env),
            headers=headers,
        )
    command, args = wrap_with_requirements(cfg.get("command", ""), cfg.get("args", []), cfg)
    return await open_tool_session(
        transport=mcp_conn.transport,
        command=command,
        args=args,
        server_url=mcp_conn.server_url,
        headers=headers,
        env=env,
    )


def _card_connection(owner: m.McpConnection | None, *, core: bool) -> dict[str, str | None]:
    """A held call's `connection_id` for its card: None for a core tool, the
    connection's id for a connection tool, and nothing when that connection
    is unresolved (approvals.allow_rules.rule_eligible refuses such a card)."""
    if core:
        return {"connection_id": None}
    if owner is None:
        return {}
    return {"connection_id": str(owner.id)}


async def run_agent(
    db: AsyncSession,
    *,
    agent: m.Agent,
    task_text: str,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    mcp_conn: m.McpConnection | None = None,
    mcp_conns: Sequence[m.McpConnection] | None = None,
    toolset: Toolset | None = None,
    parent_task_id: uuid.UUID | None = None,
    delegation_depth: int = 0,
    cancel_check: CancelCheck | None = None,
    inbox_check: InboxCheck | None = None,
    pre_decided: Decisions | None = None,
    originating_operator: str | None = None,
    task_images_raw: list[dict[str, str]] | None = None,
    resume: Resume | None = None,
) -> RunResult:
    # Each approval covers one run of its call, claimed before it runs (`claim_approval`).
    decided = pre_decided
    # The run's MCP sessions, opening in the background from before the
    # preamble on (mcp_warm); left in every case once the run is over.
    startup_box: list[mcp_warm.StartupSessions] = []
    #: The login each open session was started with, by connection.
    session_logins: dict[uuid.UUID, SessionLogin] = {}

    async def _run() -> RunResult:
        settings = get_settings()
        router = get_model_router()
        run_started = time.monotonic()

        # A resume leg continues the task its suspended leg opened; see
        # open_run_task. The run is the only place that link is recorded, so a
        # runtime that gets no run_id (a direct run_agent call in a test) simply
        # opens a fresh task, as before. The same row also carries stamped
        # pins (`mcp_connection_ids`) so an in-process run sees every login
        # the executor resolved, not just the first -- and the agent version
        # this run was pinned to at intake.
        run_row: m.AgentRun | None = (
            await db.get(m.AgentRun, run_id) if run_id is not None else None
        )
        # A rehearsal (test run) fires no plugin hook: a hook's action (a shell
        # command, an HTTP call) is an outside effect nobody can prove read-only.
        hooks_off = is_rehearsal(run_row)
        # The structured result this run owes, if any (a batch row, a flow
        # stage): it is offered submit_result and looks for its result before
        # finishing.
        result_request = result_request_of(run_row.context if run_row is not None else None)

        async def _claude_event(*args: Any, **kwargs: Any) -> DispatchResult:
            if hooks_off:
                return DispatchResult()
            return await dispatch_claude_event(*args, **kwargs)

        def _for_hooks(tc: ToolCall, decided: ToolCall) -> dict[str, Any]:
            """A call's arguments as a plugin's hook gets them: as they may be stored."""
            core = is_core_call(decided.name, routed=decided.name != tc.name)
            return kept_arguments(tc.name, tc.arguments, core=core)

        # The slash command this turn was sent with, if any (chat/service.py
        # writes it into the run's context; oc8.chat.modes reads it back).
        chat_mode = mode_from_context(run_row.context if run_row is not None else None)
        # The run (and chat) every tool event of this run names (spec §5.7).
        audit_link = run_link(run_id, run_row.context if run_row is not None else None)
        # Every behavioural field below (model, narrowing, definition, mission,
        # team-lead flag) comes from the run's pinned version, never the live
        # row -- the same answer the isolated control plane and the MCP gateway
        # give for the same run. `department.frame` stays a live read on
        # purpose: it is the tenant's ceiling and must bite mid-run.
        pinned = await resolve_version(db, run_row, agent)
        pinned_model_id = pinned_model_config_id(pinned)

        model_config: m.ModelConfig | None = None
        if pinned_model_id is not None:
            model_config = await db.get(m.ModelConfig, pinned_model_id)
        # Virtual Auto ModelConfig: keep the policy row and resolve a concrete
        # target before each completion (session latch + one-way escalation).
        auto_cfg: m.ModelConfig | None = model_config if is_auto_config(model_config) else None
        # What the Auto router judges (`route_terms`, shared with the isolated
        # runtime): the person's own message of a chat turn (`task_text`
        # carries pinned context and a mode directive on top of it), else the
        # task text of a run nobody typed; a chat turn ignores the agent's
        # remembered tier.
        _route = route_terms(
            run_row.context if run_row is not None else None,
            source=run_row.source if run_row is not None else None,
            task_text=task_text,
        )
        route_turn_text = _route.turn_text
        route_attached_chars = _route.attached_chars
        # A rehearsal (test run) learns nothing about the agent either.
        route_affinity = _route.use_affinity and not hooks_off
        cascade_flag = {"attempted": False, "escalated": False}
        # Mutated in place each step so nested completions see an escalation
        # without rebinding the names they close over.
        active_route: dict[str, Any] = {}
        if model_config is not None and auto_cfg is None:
            provider = model_config.provider
            model = model_config.model
            model_locality = model_config.locality
        elif auto_cfg is not None:
            provider = auto_cfg.provider
            model = auto_cfg.model
            # The router may pick any tier: local only when every tier is.
            model_locality = await auto_locality(db, auto_cfg)
        else:
            provider = (agent.presentation or {}).get("provider", settings.default_model_provider)
            model = settings.default_model
            model_locality = locality_for_provider(provider)
        # Gate on the CONFIGURED model, not the provider generally -- an
        # agent's model_config is what actually receives the completion
        # request, so that is what decides whether an attached image can be
        # sent along with it. Resolved here, right alongside the same
        # model_config lookup, rather than deep inside build_run_preamble.
        # For an Auto config, whether any of its tiers sees images.
        supports_vision = await view_images.model_sees_images(
            db, auto_cfg if auto_cfg is not None else model_config
        )
        task_images = [
            ImagePart(
                data=await s3.get_object(entry["bucket_key"]),
                content_type=entry["content_type"],
            )
            for entry in (task_images_raw or [])
        ]
        department = await db.get(m.Department, agent.department_id)
        frame: dict[str, Any] = department.frame if department is not None else {}
        # The agent's guardrail rules for this run (pinned payload, the
        # frame live): every connection call is decided, offered and counted
        # through them (oc8.guardrails.runtime), as in the isolated runtime.
        guardrail_ctx = await guardrail_runtime.load_guardrail_context(
            db,
            tenant_id=tenant_id,
            agent_id=agent.id,
            payload=pinned,
            frame=frame,
            agent_threshold_eur=guardrail_runtime.threshold_of(agent.presentation),
        )
        tool_policies = guardrail_ctx.assigned
        extra_conns: list[m.McpConnection] = list(mcp_conns) if mcp_conns else []
        if not extra_conns and run_row is not None:
            raw_ids = run_row.context.get("mcp_connection_ids")
            if isinstance(raw_ids, list):
                from oc8.connections.tool_connection import connection_for_context

                for raw in raw_ids:
                    loaded = await connection_for_context(db, raw)
                    if loaded is not None and loaded not in extra_conns:
                        extra_conns.append(loaded)
        if not extra_conns and mcp_conn is not None:
            extra_conns = [mcp_conn]
        #: The run's person's part ended with the words of whoever approved a
        #: call of it that is still to run (R62): the leg opens its sessions
        #: with that person's logins, and only that call may use them.
        ready_as_asked = run_row is not None and waits_as_asked(run_row.context)
        if toolset is None:
            # A tool in the user's context needs no department setup
            # (connections design): add its unbound connection.
            with as_asked(run_row, ready_as_asked):
                extra_conns += await integration_connections(
                    db,
                    agent=agent,
                    policies=tool_policies,
                    have={c.name for c in extra_conns},
                    run=run_row,
                )
        # Lazily: oc8.connections.direct_access reaches the copilot package,
        # which imports this module back (R9).
        from oc8.connections import direct_access as _direct

        # The Copilot reaches a system only through a grant in this
        # conversation, resolved for the person it acts for -- never through
        # its own department (copilot direct access §6). A run nobody is
        # present in (follow-up, messenger, trigger, delegation) gets none.
        with as_asked(run_row, ready_as_asked):
            direct_run = (
                _direct.direct_access_run(run_row, agent) if agent.is_tenant_assistant else None
            )
        #: The systems a person approved a call on that is still to be made: opened for it
        #: also when the conversation's access has ended by itself since, and only that call
        #: may go there then (`_carried`).
        ready_on_a_yes = (
            await _direct.systems_with_a_yes(db, decided.open_systems())
            if direct_run is not None and decided is not None
            else frozenset[str]()
        )
        # Whose budget line every completion of this call is booked to:
        # resolved once here, not per completion (Cost Center per member).
        usage_member = (
            direct_run.member_id if direct_run is not None else await usage_member_id(db, run_row)
        )
        if agent.is_tenant_assistant and toolset is None:
            # One row per key, of the department granting the strongest
            # right the person holds there (R23); every call is checked
            # against the right it needs on that row (R17).
            with as_asked(run_row, ready_as_asked), _direct.on_a_yes(run_row, ready_on_a_yes):
                extra_conns = (
                    await _direct.direct_connections(db, run=run_row, agent=agent, right=None)
                    if direct_run is not None
                    else []
                )

        #: The run's connections by the name its policies, sessions and routes
        #: know them by: not by the row's, which may be read again, renamed.
        conns_by_key: dict[str, m.McpConnection] = {}
        for each in extra_conns:
            conns_by_key.setdefault(each.name, each)
        if run_row is not None:
            # A shipped tool's row may not be connected, and is used all the
            # same: only one the run had connected is not, once it is no more.
            await note_connected(db, run_row, extra_conns)

        #: By connection, what it has and the run is not offered (`is_nobodys`).
        withheld_tools: dict[str, set[str]] = {}

        def _conn_named(key: str | None) -> m.McpConnection | None:
            """The run's connection under that key."""
            return conns_by_key.get(key) if key is not None else None

        def _conn_id(key: str | None) -> uuid.UUID | None:
            conn = _conn_named(key)
            return conn.id if conn is not None else None

        def _call_target(
            server: Toolset | None, owner: m.McpConnection | None, tool: str, *, core: bool
        ) -> CallTarget:
            """Where a call to `tool` (its real name) of `owner` goes, for the
            decisions about it: the connection its card names
            (`_card_connection`). A system that did not open may offer the
            tool too, which is doubt."""
            if core:
                return CallTarget(None, alone=True)
            alone = (
                not isinstance(server, RoutedToolset)
                or len(extra_conns) == 1
                or (
                    len(server.offering(tool)) == 1
                    and len(server.auth_by_connection) == len(extra_conns)
                )
            )
            return CallTarget(str(owner.id) if owner is not None else UNRESOLVED, alone=alone)

        async def _direct_view(
            asked: bool = False, carried: Collection[str] = ()
        ) -> DirectAccessView:
            """The Copilot's grants as they stand NOW. Loaded for every call,
            never cached for the run: a grant revoked or a seat lost since the
            last call bites on the next one (§4). `asked`: `runs_as_asked`.
            `carried`: `_carried`."""
            if direct_run is None:
                return NO_DIRECT_ACCESS
            with as_asked(run_row, asked), _direct.on_a_yes(run_row, carried):
                return await _direct.load_direct_access(db, run=run_row, agent=agent)

        initial_direct = await _direct_view(ready_as_asked, ready_on_a_yes)

        async def _begun_on_own() -> frozenset[str]:
            """The systems on which a call of an earlier leg was held for the person's own
            login. The turn does not go on there with another one."""
            names: set[str] = set()
            for entry in decided.resolved if direct_run is not None and decided else ():
                if entry.get(HELD_ON_ACCOUNT) != "own" or not entry.get("connection_id"):
                    continue
                held_on = uuid.UUID(str(entry["connection_id"]))
                if (conn := await replacement_of(db, held_on)) is not None:
                    names.add(conn.name)
            return frozenset(names)

        begun_on_own = initial_direct.own.keys() | await _begun_on_own()

        async def _told_why(why: Exception) -> str:
            """What the person's own login refuses a call with. The run asks them to connect it
            only if that is what is missing, and not any more once they have."""
            if run_row is not None and isinstance(why, LoginStands):
                await clear_connection_required(db, run_row, why.integration.name, None, own=True)
            elif run_row is not None and isinstance(why, ConnectionRequired):
                if not is_rehearsal(run_row):
                    await merge_context(db, run_row, {"connection_required": why.as_context()})
            return str(why)

        async def _not_on_this_login(
            conn: m.McpConnection, session: SessionLogin
        ) -> DataCheck | None:
            """Why a call may not use the login its session was opened with: a member's that
            was removed, or whose system is blocked, since; or not the person's, on whose the
            turn began. `check_data` refuses any other that was removed."""
            owner = session.owner
            if owner is None or run_row is None:
                changed_over = direct_run is not None and conn.name in begun_on_own
                return DataCheck(refusal=no_access_text(), unjudged=True) if changed_over else None
            if direct_run is not None:
                return None  # Oscar's login is looked up anew for each call
            why: ConnectionRequired | PermissionError | None = await blocked_login(db, conn)
            if why is None:
                if await still_stored(db, session):
                    return None
                # Only its owner can connect it again, and is told so when they ask.
                asker = await resolve_asker(db, run_row)
                if asker.kind == "person" and asker.member_id == owner:
                    why = await own_login_gone(db, member_id=owner, conn=conn)
            if why is None:
                return DataCheck(refusal=no_access_text(), unjudged=True)
            return DataCheck(refusal=await _told_why(why), unjudged=True)

        # Writes a person approved that had PASSED the read-before-write gate
        # before they were parked (the raiser marks the approval, see
        # resolve_tool_approval). A resumed leg starts with a fresh ledger, so
        # such an approval waives the gate for the one call it covers; an
        # approval without the mark never does -- it may have been raised
        # before that gate ever ran. Only an UNUSED approval counts: one a
        # call already claimed (`claim_approval`) proves nothing any more.
        def _open_proof(connection: str | None, call: HeldCall, call_id: str) -> bool:
            """Whether an approval this call may run on carries the proof:
            the one already claimed for this very call, or an unused one."""
            # The run's own record of its approvals, as it stands now: what
            # carries the proof, and what a claim has used up.
            unused = Decisions(run_row.context) if run_row is not None else decided
            if unused is None:
                return False
            mine = _claimed(call_id, call)
            # A decision handed in as a plain map has no approval ids; its
            # claim then names no entry here, and the run's open ones count.
            keys = [mine] if mine in unused.entries else unused.open_for(call)
            return any(
                (entry := unused.entries.get(key)) is not None
                and entry.get("read_before_write_ok") is True
                and (entry.get("gate_connection") or "oc8") == (connection or "oc8")
                for key in keys
            )

        #: tool call id -> (the call, the approval claimed for it before it
        #: ran). Bound to the call: a call id is the model's, and a
        #: different call reusing it must never ride on this claim.
        claimed: dict[str, tuple[HeldCall, str]] = {}
        #: Every call id the run used, so a reused one is renamed on arrival
        #: (`unique_call_ids`): this leg's, earlier legs' recorded calls and
        #: the calls an approval was claimed for -- as /step does. "held" is
        #: the held re-run's own.
        seen_call_ids: set[str] = {"held"}
        if run_row is not None:
            seen_call_ids.update(
                str(c["id"])
                for c in run_row.context.get("toolCalls") or []
                if isinstance(c, dict) and c.get("id")
            )
            seen_call_ids.update(
                str(c["call_id"])
                for c in run_row.context.get("consumed_tool_approvals") or []
                if isinstance(c, dict) and c.get("call_id")
            )

        def _claimed(call_id: str, call: HeldCall) -> str | None:
            """The approval claimed for THIS call -- same id, same call."""
            mine = claimed.get(call_id)
            return mine[1] if mine is not None and mine[0] == call else None

        #: call id -> the call: an approval this call may run on, decided but
        #: not yet claimed. The claim waits for dispatch (`_claim_at_dispatch`):
        #: a call refused before it runs -- the usage limit, a guard -- must
        #: not spend a person's "yes".
        reserved: dict[str, HeldCall] = {}

        async def _drop_for_another_login(call: HeldCall) -> None:
            """A person's yes to a direct call was to one on the login its card was raised
            for. It may lead to another account by now: then they are asked anew."""
            if direct_run is None or decided is None or not decided.open_for(call):
                return
            session = next(
                (
                    login
                    for conn, login in session_logins.items()
                    if str(conn) == call.connection_id
                ),
                None,
            )
            now = await _direct.login_mark(db, session.login) if session is not None else None
            for key in decided.open_for(call):
                if decided.entries[key].get(HELD_ON_LOGIN, now) != now:
                    decided.discard(key)

        async def _reserve(call_id: str, call: HeldCall) -> bool:
            """Whether an unused approval covers this call, set aside for it
            (claimed only at dispatch). Counts the ones other calls of this
            leg set aside, so one approval never covers two calls."""
            if _claimed(call_id, call) is not None or reserved.get(call_id) == call:
                return True
            if call_id in claimed or call_id in reserved or decided is None:
                return False
            await drop_used(db, run_row, decided, call)
            await _drop_for_another_login(call)
            others = sum(1 for s in reserved.values() if s == call)
            if decided.available(call) - others <= 0:
                return False
            reserved[call_id] = call
            return True

        def _carried(call_key: str | None, call: HeldCall) -> tuple[str, ...]:
            """The call's system, when a person approved this very call on it and the approval
            is unused: their yes carries the call although the access has ended since. It must
            then use the approval up, needed or not, so that it does so once."""
            if direct_run is None or decided is None or call_key is None:
                return ()
            return (call_key,) if decided.carries(call, _conn_id(call_key)) else ()

        def _approved(call_id: str, call: HeldCall) -> bool:
            """A person's approval covers this very call (claimed or set aside)."""
            return _claimed(call_id, call) is not None or reserved.get(call_id) == call

        def _yes(call_id: str, call: HeldCall) -> str | None:
            """The approval this call runs on: claimed for it, or set aside."""
            if reserved.get(call_id) == call and decided is not None:
                return next(iter(decided.open_for(call)), None)
            return _claimed(call_id, call)

        async def _claim_at_dispatch(
            call_id: str, call: HeldCall, ctx: dict[str, Any] | None = None
        ) -> bool:
            """Claim the approval set aside for this call, just before it runs;
            True when there is none to claim. False: a racing request used it
            -- the call must not run."""
            if reserved.get(call_id) != call:
                return True
            del reserved[call_id]
            return await _claim(call_id, call, ctx)

        async def _claim(call_id: str, call: HeldCall, ctx: dict[str, Any] | None = None) -> bool:
            """Claim one unused approval of this call before it runs (once per
            call); False when none is left -- the call is asked again."""
            if _claimed(call_id, call) is not None:
                return True
            if call_id in claimed or decided is None or not decided.approved(call):
                return False
            key = await claim_approval(db, run_row, decided, call, call_id=call_id, ctx=ctx)
            if key is None:
                return False
            claimed[call_id] = (call, key)
            return True

        async def _direct_right_check(
            decision: Decision,
            *,
            view: DirectAccessView,
            call_key: str | None,
            owner: m.McpConnection | None,
            right: str,
        ) -> Decision:
            """A direct call runs only on a row of a department that grants
            the right it needs, for the person as they stand now (R17): never
            on another department's identity. The run opened each key on its
            strongest department's row (R23), so this bites only when that
            department no longer grants the right (a seat or a policy lost)."""
            if call_key is None:
                return decision
            if call_key in view.own:
                # On the system's shared row, never a department's own.
                if owner is not None and serves_own_login(owner, call_key):
                    return decision
                return Decision(
                    Effect.DENY,
                    f"this conversation does not reach {call_key!r} through the person's own login",
                    reason_code=NOT_THIS_CONNECTION,
                )
            departments = view.granted.get(call_key, ())
            granting = {d for d, policy in departments if policy.has_right(right)}
            if owner is not None and owner.department_id is not None:
                allowed = owner.department_id in granting
            elif owner is not None:
                # An organisation-wide row: allowed when some department that
                # grants the right would, on its own, run the call on it --
                # i.e. it has no connected row of its own. The row is already
                # a candidate, so this never materialises one.
                allowed = False
                for department_id, policy in departments:
                    if not policy.has_right(right):
                        continue
                    expected = await direct_connection(
                        db,
                        tenant_id=tenant_id,
                        tool_key=call_key,
                        departments=[(department_id, policy)],
                        right=right,
                    )
                    if expected is not None and expected.id == owner.id:
                        allowed = True
                        break
            else:
                allowed = False
            if allowed:
                return decision
            action = "read" if right == "read" else "change"
            return Decision(
                Effect.DENY,
                f"this conversation reaches {call_key!r} through another department; "
                f"this {action} is not possible here",
                reason_code=NOT_THIS_CONNECTION,
            )

        async def _own_login_left(
            decision: Decision, *, view: DirectAccessView, call_key: str | None, call: HeldCall
        ) -> Decision:
            """A call that was to run on the person's own login, which is gone by now: refused,
            also where the conversation could reach the system on the organisation's, and they
            are asked to connect theirs. Said of a call they approved, too."""
            if direct_run is None or run_row is None:
                return decision
            gone = None
            if call_key is not None and call_key in begun_on_own and call_key not in view.own:
                gone = _conn_named(call_key)
            elif decision.effect is Effect.DENY and decided is not None:
                for entry in decided.open_on_its_system(call):
                    if entry.get(HELD_ON_ACCOUNT) != "own":
                        continue
                    held_on = await replacement_of(db, uuid.UUID(str(entry["connection_id"])))
                    if held_on is not None and held_on.name not in view.own:
                        gone = held_on
            why = (
                await own_login_gone(
                    db,
                    member_id=direct_run.member_id,
                    conn=gone,
                    unreached_by=run_row,
                    followup=direct_run.door == "followup",
                )
                if gone is not None
                else None
            )
            if why is None:
                return decision
            told = await _told_why(why)
            if decision.reason == SYSTEM_CHANGED_TEXT:
                return decision
            return Decision(Effect.DENY, told, reason_code=NOT_THIS_CONNECTION)

        if toolset is not None:
            connection_config: dict[str, Any] = {}
            connection_key: str | None = CODING_FRAME_KEY
            tool_scopes: dict[str, Any] | None = {
                right: [n for n, r in CODING_TOOL_RIGHTS.items() if r == right]
                for right in ("read", "modify")
            }
            value_spec: dict[str, Any] | None = None
            focus_spec: dict[str, Any] | None = None
            outward_tools: list[str] | None = None
            guardrail_attribute_specs: list[dict[str, Any]] = []
            recipient_fields: dict[str, tuple[str, ...]] | None = None
        elif extra_conns:
            auth = _mcp_auth(extra_conns[0])
            connection_key = auth.connection_key
            connection_config = (
                extra_conns[0].config if isinstance(extra_conns[0].config, dict) else {}
            )
            tool_scopes = auth.tool_scopes
            value_spec = auth.value_spec
            focus_spec = auth.focus_spec
            outward_tools = auth.outward_tools
            guardrail_attribute_specs = auth.guardrail_attribute_specs
            recipient_fields = auth.recipient_fields
        else:
            connection_config = {}
            connection_key = None
            tool_scopes = None
            value_spec = None
            focus_spec = None
            outward_tools = None
            guardrail_attribute_specs = []
            recipient_fields = None

        async def _link_ctx(connection_name: str | None) -> LinkContext | None:
            # The connection that owns the tool, with its RESOLVED env: a
            # personal login's base URL lives there, not in the config.
            owner = _conn_named(connection_name)
            if owner is None and len(extra_conns) == 1:
                owner = extra_conns[0]
            # Declared at all? Resolving the env can mint a token; a connection
            # whose capa declares no links must not pay for that on every call.
            declared = link_context(owner)
            if owner is None or declared is None:
                return None
            try:
                if run_row is not None:
                    env = (await run_mcp_env(db, run=run_row, conn=owner)).env
                else:
                    await require_enabled(db, owner)
                    await require_usable_login(db, owner)
                    cfg = owner.config if isinstance(owner.config, dict) else {}
                    env = await resolve_mcp_env(
                        db, tenant_id=tenant_id, cfg=cfg, connection_name=owner.name
                    )
            except ConnectionRequired:
                return None
            except Exception:
                # A secret or an OAuth mint that fails here would otherwise
                # raise into a call that already succeeded; it only costs links.
                logger.warning(
                    "record link env for %s could not be resolved", owner.name, exc_info=True
                )
                return None
            return replace(declared, env=env)

        async def _record_url(
            name: str,
            arguments: dict[str, Any],
            connection_name: str | None = None,
            spec: dict[str, Any] | None = None,
            config: dict[str, Any] | None = None,
        ) -> str | None:
            # The address of the record this call names, from the owning
            # capa's record_url declaration -- the same one the gateway and the
            # isolated runtime use.
            ident = the_record(
                record_identities(name, arguments, spec if spec is not None else focus_spec, config)
            )
            if ident is None:
                return None
            return link_for(
                await _link_ctx(connection_name), entity=ident[0], ref=ident[1], args=arguments
            )

        resume_task_id: uuid.UUID | None = run_row.task_id if run_row is not None else None
        task = await open_run_task(
            db,
            agent=agent,
            task_text=task_text,
            tenant_id=tenant_id,
            parent_task_id=parent_task_id,
            delegation_depth=delegation_depth,
            resume_task_id=resume_task_id,
            rehearsal=hooks_off,
        )
        if run_row is not None:
            # From here on, however the run ends: who may read the task's title and what
            # closes the task are both found by its run.
            run_row.task_id = task.id
        # The conversation (else task chain) this run's record links are issued
        # in and checked against -- the executor computes the same one.
        links_scope = await link_scope(db, run=run_row, task_id=task.id)

        budget = await check_budget(db, tenant_id=tenant_id, department_id=agent.department_id)
        if budget.hard_exceeded:
            record_budget_exceeded("hard")
            task.state = "budget_exceeded"
            # Freeze the whole breaching scope (agent/department/tenant), cancel its
            # queued runs, and raise one budget_incident approval (§15.4 A2). Replaces
            # the old single-agent pause; add/flush only -- the executor commits. The
            # trigger writes the budget audit event itself.
            await trigger_budget_hard_stop(db, tenant_id=tenant_id, breaching_agent=agent)
            await record_activity(
                db,
                tenant_id=tenant_id,
                agent_id=agent.id,
                status="warning",
                message=f"{agent.name} paused: token budget exceeded",
            )
            return RunResult(task.id, agent.id, "budget_exceeded", "Token budget exceeded.", [], 0)
        if budget.soft_exceeded:
            record_budget_exceeded("soft")
            await record_activity(
                db,
                tenant_id=tenant_id,
                agent_id=agent.id,
                status="warning",
                message=f"{agent.name} is approaching its token budget",
            )

        anchor = await maybe_create_anchor(
            db, tenant_id=tenant_id, agent_id=agent.id, task_id=task.id, task_text=task_text
        )

        # Computed once here and reused inside loop() below (a closure
        # variable, since _max_steps is a pure function of the PINNED
        # definition -- resolve_version(...)["definition"], never the live
        # agent row, so a mid-run edit to the step budget can't move the
        # goalposts under a run already in flight) rather than a second,
        # separately-named call to _max_steps -- both the preamble's
        # step-budget line and the loop's own range bound must agree on the
        # same number.
        max_steps = _max_steps(
            pinned["definition"], chat_assistant=is_assistant_chat_turn(agent, run_row)
        )

        # Seeded from the shared preamble so an isolated run gets exactly the same
        # context (memory, KB, roster, skills catalog) as this one -- see
        # oc8.agent.preamble.
        if toolset is None and extra_conns:
            # Resolve each connection's account now (database, one after the
            # other), then let the handshakes run while the preamble searches
            # knowledge and recalls memory -- they are claimed when the loop
            # starts. Before, they ran after it, one connection at a time.
            prepared: list[tuple[Any, Any, BaseException | None]] = []
            for conn in extra_conns:
                try:
                    with (
                        as_asked(run_row, ready_as_asked),
                        _direct.on_a_yes(run_row, ready_on_a_yes),
                    ):
                        opened_cm = await _open_mcp_session(
                            db,
                            tenant_id=tenant_id,
                            mcp_conn=conn,
                            run=run_row,
                            record=False,
                            logins=session_logins,
                        )
                except Exception as exc:
                    prepared.append((conn, None, exc))
                else:
                    prepared.append((conn, opened_cm, None))
            startup_box.append(mcp_warm.StartupSessions(prepared))

        preamble = await build_run_preamble(
            db,
            agent=agent,
            tenant_id=tenant_id,
            task_text=task_text,
            frame=frame,
            model_locality=model_locality,
            caps=resolve_caps(model_config.params if model_config is not None else None),
            max_steps=max_steps,
            task_images=task_images,
            supports_vision=supports_vision,
            task=task,
            run_id=run_id,
            pinned=pinned,
            # A chat turn reads its conversation here, as native turns; every
            # other runtime gets it flattened (runtime/executor.py).
            replay=chat_replay_of(run_row.context or {}) if run_row is not None else None,
            resume=resume,
        )
        messages: list[NeutralMessage] = list(preamble.messages)
        # Images view_images showed in the current turn and not yet appended
        # to `messages` (the turn's calls are still running).
        unshown_viewed: list[view_images.ViewedImage] = []
        carried = (run_row.context or {}).get(view_images.CARRIED_KEY) if run_row else None
        if carried is not None:
            assert run_row is not None
            # A resumed leg: the images the run viewed before the pause, as
            # one user message after the resume instruction -- only for a
            # model that sees them -- and off the run once taken.
            shown = view_images.carried_images_parts(carried) if supports_vision else []
            if shown:
                messages.append(NeutralMessage(role="user", content=shown))
            await write_back_context(
                db, run_row, before={view_images.CARRIED_KEY: carried}, after={}
            )

        def _needs_vision_of(msgs: list[NeutralMessage]) -> bool:
            """Whether a completion of `msgs` must reach a model that sees
            images: the task's own -- which the preamble attaches only for a
            model that sees them (`supports_vision`) -- or one the agent
            viewed (view_images). Task images a model without vision never
            gets must not strip its fallbacks that cannot see either."""
            return (bool(task_images) and supports_vision) or view_images.holds_viewed_image_parts(
                msgs
            )

        def _needs_vision() -> bool:
            return _needs_vision_of(messages)

        if run_id is not None:
            # Inputs an earlier leg of this run already received: a leg starts
            # from a fresh conversation, and the stamped rows are the durable
            # copy of those messages (spec §3.2, take_run_inputs).
            from oc8.runtime.run_inputs import delivered_run_inputs, format_input_message

            for earlier in await delivered_run_inputs(db, run_id=run_id):
                # Again: a leg that died after the stamp never noted it.
                if run_row is not None:
                    await record_text_author(db, run_row, earlier.author_member_id)
                messages.append(
                    NeutralMessage(
                        role="user",
                        content=format_input_message(earlier.author_name, earlier.text),
                    )
                )
        assigned_skills = preamble.assigned_skills
        skill_tool_names = preamble.skill_tool_names
        # One-way over the run: a run that starts already restricted (a
        # wake-up that reads a restricted sub-run's result, a resumed leg)
        # stays so, not only one whose own preamble read restricted text.
        contains_restricted = preamble.contains_restricted or bool(
            run_row is not None and (run_row.context or {}).get("contains_restricted")
        )
        if contains_restricted and run_row is not None:
            # Restricted from the start (knowledge, replayed answers): on the
            # run now, so a reply recorded after a crash honours it too (see
            # _mark_restricted).
            await merge_context(db, run_row, {"contains_restricted": True})
        has_knowledge = preamble.has_knowledge
        has_instruction_files = preamble.has_instruction_files
        copilot_permissions = preamble.copilot_permissions
        copilot_has_member = preamble.copilot_has_member
        # Once per run, from the chat row itself: a delegated sub-run or a
        # wake-up of a temporary chat keeps no notes either (`chat.temporary`).
        temporary_chat = await in_temporary_chat(
            db, run_row.context if run_row is not None else None
        )
        produces_board = preamble.produces_board
        has_web_search = preamble.has_web_search
        world_tools = preamble.world_tools
        # C3's step stamp uses the SAME resolved timezone as A2's "Now" line
        # above, instead of re-resolving it -- consumed by the harness.shape()
        # call inside loop() below.
        tz = preamble.tz
        tool_trace: list[dict[str, Any]] = []
        # Sub-runs created by delegate_task. run_agent must not publish them (see
        # _delegate); every return below hands them to execute_run instead.
        pending_runs: list[uuid.UUID] = []
        # Every render_component call this run makes, in order -- durable (see
        # RunResult.rendered_components), unlike the WS-only publish alongside
        # it: an unattended run (chat/cron) has no live viewer to catch that
        # event, so this is the only copy that survives past the moment it fired.
        rendered_components: list[dict[str, Any]] = []
        # The latest todo_write call's list, replaced wholesale on every call
        # (see RunResult.todos) -- not accumulated like rendered_components.
        todos: list[dict[str, str]] = []
        session_state = {"started": False}
        # The step a live reasoning fragment belongs to; set as each step opens.
        live_step = {"no": 0}

        def _hook_ctx(**extra: Any) -> dict[str, Any]:
            return base_payload(
                tenant_id=tenant_id,
                agent_id=agent.id,
                run_id=run_id,
                task_id=task.id,
                **extra,
            )

        async def _live_tool_call(entry: dict[str, Any]) -> None:
            # Persist THEN publish, same order as every other realtime helper
            # in this file (e.g. approval.created below) -- a WS subscriber
            # that reconnects a moment later must find the row already
            # holding what the event just told it about, not a race where
            # the live push arrives before a fresh GET would see it.
            # `run_row` is None for a run_agent call with no run_id (e.g. a
            # test calling this directly) -- nothing to persist or publish
            # to, so this is a no-op rather than an error.
            if run_id is None or run_row is None:
                return
            await append_tool_call(db, run_row, entry)
            # A message sent into a conversation goes into its log.
            conn_id = _conn_id(entry.get("connection"))
            await record_outbound_call(
                db,
                run_row,
                entry,
                sent_on=session_logins.get(conn_id) if conn_id is not None else None,
            )
            await publish_run_tool_call(
                tenant_id, run_id=run_id, agent_id=agent.id, call=entry, db=db
            )

        async def _finish_step_timing(rec: dict[str, Any], tool_wait_ms: int) -> None:
            # note_tools/finish_step are dev's own capture
            # (oc8.agent.harness.step_timing, unchanged here) -- this only
            # adds the live-publish side that capture never had. No DB write
            # of its own, unlike _live_tool_call above: stepTimings has no
            # incremental append path, and this run's own step_timings list
            # already lands durably through the executor's terminal
            # merge_context({"stepTimings": result.step_timings, ...}); this
            # only spares an already-open tab the wait for that reload. Same
            # no-run no-op as _live_tool_call.
            note_tools(rec, tool_wait_ms)
            finish_step(rec)
            if run_id is None:
                return
            await publish_run_step_timing(
                tenant_id,
                run_id=run_id,
                agent_id=agent.id,
                timing=step_timing_dto(rec),
                db=db,
            )

        async def _live_token_delta(text: str) -> None:
            # No DB write here, unlike _live_tool_call above -- the full text
            # still lands durably once the turn finishes (the transcript
            # entry loop() already appends below), so there is nothing a
            # fresh mid-turn page load would be missing by skipping these
            # fragments. Same no-run no-op as _live_tool_call.
            if run_id is None:
                return
            await publish_run_token_delta(
                tenant_id,
                run_id=run_id,
                agent_id=agent.id,
                text=text,
                db=db,
                step=live_step["no"],
            )

        async def _live_reasoning_delta(text: str) -> None:
            # Same no-DB-write rule as _live_token_delta: the step's reasoning
            # lands on its stepTimings entry (note_reasoning) when it ends.
            if run_id is None:
                return
            await publish_run_reasoning_delta(
                tenant_id,
                run_id=run_id,
                agent_id=agent.id,
                step=live_step["no"],
                text=text,
                db=db,
            )

        startup_unavailable: list[dict[str, Any]] = []

        async def loop(tools: list[NeutralTool], server: Toolset | None) -> RunResult:
            nonlocal model_config, provider, model, model_locality, chat_mode
            active_skills: list[LoadedSkill] = []
            # The edition tools this leg offers, computed once: the same offer
            # builds the tool list, feeds the PEP and gates the dispatch. The
            # agent's own names (MCP tools, advertised and real; skill tools)
            # are taken -- an edition tool never shadows one.
            taken = {t.name for t in tools} | set(skill_tool_names)
            if isinstance(server, RoutedToolset):
                taken |= {found.tool for t in tools if (found := server.route(t.name)) is not None}
            edition_taken = frozenset(taken)
            #: The door whose rules hold: words from a messenger may come into a running turn.
            door = await rights_door(db, run_row) if run_row is not None else None

            async def _edition() -> EditionOffer:
                return await edition_offer(
                    tenant_id,
                    door=await rights_chat_door(db, run_row) if run_row is not None else None,
                    taken=edition_taken,
                    chat_mode=chat_mode,
                )

            edition = await _edition()

            # Once per leg: the chat's base exists from the first large upload,
            # before the turn is sent.
            from oc8.chat.files_kb import chat_has_files

            has_chat_files = await chat_has_files(
                db, run_row.context if run_row is not None else None
            )

            async def _mark_restricted() -> None:
                # One-way: restricted text is in the transcript from here on, so
                # every later completion says so and the router refuses a cloud
                # model or fallback. The step helpers below read the flag late,
                # on purpose -- each call sees the run's current state.
                nonlocal contains_restricted
                contains_restricted = True
                # Persisted now, not only through the RunResult: the call's
                # result preview is already on the run's toolCalls (see
                # _live_tool_call), and a leg that crashes before returning
                # would otherwise leave the reply's work digest unrestricted
                # (same one-way write as the isolated runtime's /step).
                if run_row is not None:
                    await merge_context(db, run_row, {"contains_restricted": True})

            def _offered() -> list[NeutralTool]:
                # Shared with the isolated runtime so both offer the same list --
                # see oc8.agent.control_tools.
                return offered_tools(
                    agent,
                    is_team_lead=bool(pinned["is_team_lead"]),
                    assigned_skills=assigned_skills,
                    active_skills=active_skills,
                    mcp_tools=tools,
                    has_knowledge=has_knowledge
                    or has_released_knowledge(run_row.context if run_row is not None else None),
                    has_instruction_files=has_instruction_files,
                    copilot_permissions=copilot_permissions,
                    copilot_has_member=copilot_has_member,
                    produces_board=produces_board,
                    has_context=has_readable_context(
                        run_row.context if run_row is not None else None
                    ),
                    has_chat_files=has_chat_files,
                    # The in-process engine is the one runtime with no
                    # /workspace mount of its own -- see offered_tools' docstring.
                    offer_write_output_file=True,
                    # No /workspace either: view_images names the run's files.
                    offer_view_images=supports_vision,
                    view_images_from=view_images.FROM_RUN_FILES,
                    chat_mode=chat_mode,
                    copilot_door=door if agent.is_tenant_assistant else None,
                    edition_tools=edition.neutral_tools(),
                    offer_direct_access=initial_direct.present_member and not ready_as_asked,
                    submit_result=submit_result_tool(result_request),
                    offer_web_search=has_web_search,
                    world_tools=world_tools,
                    temporary_chat=temporary_chat,
                    offer_fetch_url=fetch_url_offered(
                        agent,
                        source=run_row.source if run_row is not None else None,
                        context=run_row.context if run_row is not None else None,
                        skill_texts=[s.definition.instruction for s in active_skills],
                    ),
                )

            async def _held_file_terms(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                # The card of a held call that takes a file names that file,
                # where it goes and, rendered once the card is committed, a
                # preview of it (`oc8.previews.card`).
                paths = next(
                    (
                        decode_file_paths(list(t.file_arguments))
                        for t in _offered()
                        if t.name == name and t.file_arguments
                    ),
                    [],
                )
                return await held_file_terms(
                    db, files=current_run_files(), arguments=arguments, paths=paths
                )

            # Per-run harness state (spec §3.3): the repeat-call tracker and the
            # tool-output budget, in memory for the lifetime of this loop -- a
            # fresh run_agent call (including a resumed/forked run) starts from
            # zero, an accepted heuristic cost rather than a durable counter.
            harness = Harness(
                caps=resolve_caps(model_config.params if model_config is not None else None)
            )
            if startup_unavailable:
                harness.state.unavailable_connections = list(startup_unavailable)
            # Web scopes recorded on an earlier leg of this run (an approval
            # resumes it as a new run_agent call), and the ones the person
            # approved themselves on this turn (b_web_access).
            run_ctx = run_row.context if run_row is not None else None
            harness.state.web_scopes = {
                str(scope) for scope in (run_ctx or {}).get(WEB_SCOPES_CONTEXT_KEY) or []
            }
            web_consent = await web_consent_now(db, run_row, harness.state)
            # A test run: only provably read-only calls execute (agent/rehearsal.py).
            rehearsal = is_rehearsal(run_row)
            definition = agent.definition if isinstance(agent.definition, dict) else {}
            basic = guardrail_ctx.rules.basic

            def _call_tier(
                tc: ToolCall,
                *,
                scopes: dict[str, Any] | None,
                config: dict[str, Any],
                advertised: str | None = None,
            ) -> RiskTier:
                """The call's risk tier, as the B gate tiers it: also stored on
                a held call's card, which is what "always allow" reads."""
                shown = advertised or tc.name
                offered = next((tool for tool in _offered() if tool.name == shown), None)
                return classify_tier(
                    tc.name,
                    scopes=scopes,
                    config=config,
                    annotations=offered.annotations if offered is not None else None,
                    arguments=tc.arguments,
                    core=is_core_call(tc.name, routed=shown != tc.name),
                )

            def _input_schema(shown: str) -> dict[str, Any] | None:
                """The input schema of the tool the model was offered as
                `shown`: which condition fields apply to the call."""
                offered = next((tool for tool in _offered() if tool.name == shown), None)
                return offered.parameters if offered is not None else None

            def _limits(
                call_key: str | None,
                tool: str,
                *,
                tier: RiskTier,
                right: str,
                config: dict[str, Any] | None,
                arguments: dict[str, Any],
            ) -> tuple[UsageLimit, ...]:
                """The usage limits a call counts against (its rules and the
                admin floor)."""
                return guardrail_runtime.usage_limits(
                    guardrail_ctx,
                    connection=call_key,
                    tool=tool,
                    tier=tier,
                    right=right,
                    config=config,
                    arguments=arguments,
                )

            def _granted_limits(
                view: DirectAccessView,
                call_key: str | None,
                tool: str,
                *,
                config: dict[str, Any] | None,
                arguments: dict[str, Any],
            ) -> tuple[UsageLimit, ...]:
                """The usage limits a direct call counts against: those of the person's
                departments that lend the system."""
                policy = direct_limits(
                    view, connection_key=call_key or "", narrowing=pinned["narrowing"] or {}
                )
                return counted_limits(
                    lambda name: usage_limits_for(policy, name),
                    config=config,
                    tool=tool,
                    arguments=arguments,
                )

            def _simulate(
                tc: ToolCall,
                *,
                scopes: dict[str, Any] | None,
                config: dict[str, Any],
                advertised: str | None = None,
                needs_approval: bool = False,
            ) -> Simulated | None:
                """In a rehearsal, the simulated answer to this call instead of
                running it; None runs it. Asked after the policy decision, so a
                denial stays a denial. A call to a connection whose account is
                missing would ask a person for it."""
                if not rehearsal:
                    return None
                shown = advertised or tc.name
                if shown != FIND_TOOLS.name and any(
                    isinstance(entry.get("connection_required"), dict)
                    and _reaches(entry, ToolCall(id=tc.id, name=shown, arguments=tc.arguments))
                    for entry in startup_unavailable
                ):
                    return human_wait("account")
                if has_claude_hook(tenant_id, "PreToolUse", tool_name=shown):
                    # No hook runs in a rehearsal, so one that could block this
                    # call is never asked: fail closed and do not run it.
                    return changing_call()
                return decide_dispatch(
                    shown,
                    edition=edition.claims(shown),
                    skill=shown in skill_tool_names,
                    tier=lambda: _call_tier(
                        tc, scopes=scopes, config=config, advertised=advertised
                    ),
                    needs_approval=needs_approval,
                )

            def _gate(
                tc: ToolCall,
                *,
                scopes: dict[str, Any] | None,
                config: dict[str, Any],
                connection: str | None,
                spec: dict[str, Any] | None,
                advertised: str | None = None,
                direct: bool = False,
                rules_decided: bool = False,
            ) -> GateVerdict:
                # `tc` carries the real tool name; the offer (and its
                # annotations) is listed under the name the model saw, which a
                # route qualifies. A routed name that matches a core tool is
                # tiered as the connection's tool it is, not by the core tier.
                tier = _call_tier(tc, scopes=scopes, config=config, advertised=advertised)
                # Only the core fetch_url / web_search reach the web through
                # oc8: a connection's tool of the same name is not asked about.
                web_core = is_core_call(tc.name, routed=(advertised or tc.name) != tc.name)
                return harness.gate(
                    tc,
                    tier=tier,
                    ledger=harness.state.ledger,
                    connection=connection or "oc8",
                    config=config,
                    basic=basic,
                    rules_decided=rules_decided,
                    record_label=describe_call(tc.name, tc.arguments, spec, config) or "",
                    identity=None,
                    identities=record_identities(tc.name, tc.arguments, spec, config),
                    procedures=_active_procedures(active_skills),
                    # A direct call of the Copilot's: every write asks the
                    # person, whatever the autonomy (§1).
                    always_ask_writes=direct,
                    web_consent=web_consent,
                    web_core=web_core,
                    web_refusal=(
                        web_call_refusal(
                            agent,
                            tc.name,
                            tc.arguments,
                            source=run_row.source if run_row is not None else None,
                            context=run_row.context if run_row is not None else None,
                            definition=pinned["definition"],
                            skill_texts=[s.definition.instruction for s in active_skills],
                        )
                        if web_core and tc.name in WEB_TOOLS
                        else None
                    ),
                )

            def _session_login(call_key: str | None) -> uuid.UUID | None:
                conn = _conn_named(call_key)
                session = session_logins.get(conn.id) if conn is not None else None
                return session.login if session is not None else None

            async def _already_waits(
                tool: str,
                arguments: dict[str, Any],
                owner: m.McpConnection | None,
                login: uuid.UUID | None,
            ) -> str | None:
                """Why nobody is asked: the person already has a card for this very call,
                of another turn of the conversation. Oscar's turns only: they alone go on
                beside one that waits, on the same task."""
                if direct_run is None or run_row is None:
                    return None
                from oc8.copilot.direct_access import ALREADY_WAITS, already_waits

                waits = await already_waits(
                    db,
                    direct=direct_run,
                    run=run_row,
                    tool=tool,
                    arguments=arguments,
                    connection=owner,
                    login=login,
                )
                return ALREADY_WAITS if waits else None

            async def _direct_hold_terms(
                conn_key: str | None, decision: Decision, tool_name: str
            ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
                """A held direct write's (title, payload additions, raise
                kwargs), or None outside a direct-access run. The person
                decides it first -- in no department, announced to them alone
                (R21, R22). When a department's own policy holds it too, that
                department's approvers are asked once the person approved
                (spec §1: a policy only adds a gate; decide_approval raises
                their card). The payload names the conversation (a deleted
                chat expires it) and the run the decision resumes."""
                if direct_run is None or run_row is None:
                    return None
                from oc8.runtime.fencing import one_line

                hold = await _direct.direct_hold(
                    db,
                    run=run_row,
                    conn=_conn_named(conn_key),
                    decision=decision,
                    direct=direct_run,
                    login=_session_login(conn_key),
                )
                # A read is held for the messenger's words, or by a department's own rule.
                changes = decision.context.get("right") != "read"
                name = one_line(str(hold.payload.get("member_name") or ""), 120)
                label = one_line(str(hold.payload.get("label") or conn_key or ""), 120)
                extra: dict[str, Any] = {
                    "direct_access": hold.payload,
                    "run_id": str(run_row.id),
                    "i18n": {
                        "de": {
                            "title": f"Oscar im Auftrag von {name}: {label} "
                            f"{'ändern' if changes else 'lesen'} ({tool_name})"
                        }
                    },
                }
                kwargs: dict[str, Any] = {
                    "department_id": None,
                    "announce_to_member": direct_run.member_id,
                }
                does = "change" if changes else "read"
                return f"Oscar on behalf of {name}: {does} {label} ({tool_name})", extra, kwargs

            def _skill_snapshot() -> dict[str, Any]:
                """The active skills' guardrails, stored with a held call. A
                resume leg starts with no active skills, and the answer may lift
                the value over a threshold that was in force when the call was
                made -- so the re-run is decided with these too."""
                return {
                    "skill_guards": [
                        {"gt": g.gt, "metric": g.metric}
                        for s in active_skills
                        for g in s.definition.guardrails
                        if g.type == "value_threshold" and g.then == "require_approval"
                    ],
                    "skill_tool_names": sorted(s.tool_name for s in active_skills),
                }

            async def _data_check(
                real: str,
                arguments: dict[str, Any],
                call_key: str | None,
                asked: bool = False,
                carried: Collection[str] = (),
            ) -> DataCheck:
                """Whether a connection call's data may reach whoever asked
                (`oc8.data_rights`), judged per call and on what would be
                sent, with the login its open session runs on. Without a run
                nobody can say who asked, so it may not.
                `asked`: the call `runs_as_asked`; any other may not use a
                session opened for that one on a login it would not get. Nor
                one opened for an approved call alone (`carried`)."""
                if toolset is not None or call_key is None:
                    # The caller's own tools, or a run with no system at all.
                    return DataCheck()
                conn = _conn_named(call_key)
                if conn is None or run_row is None:
                    return no_connection()
                # As stored now. A row retired into another still has the
                # rights of its name, and is checked for them.
                stored = await replacement_of(db, conn.id)
                if stored is None or disconnected_since(run_row.context, stored):
                    # Deleted, or disconnected since the run had it.
                    return no_connection()
                session = session_logins.get(conn.id)
                if call_key in initial_direct.ended and not carried:
                    return DataCheck(refusal=no_access_text(), unjudged=True)
                if session is not None and (refused := await _not_on_this_login(conn, session)):
                    return refused
                # Oscar's session may have been started on a login that is gone, or no longer
                # the one the call would get: neither the person's own nor the organisation's
                # stands in for the other.
                if session is not None and (
                    direct_run is not None or (ready_as_asked and not asked)
                ):
                    try:
                        with as_asked(run_row, asked), _direct.on_a_yes(run_row, carried):
                            login = await login_now(
                                db,
                                run=run_row,
                                agent=agent,
                                conn=conn,
                                # As the session was opened.
                                tool=real if direct_run is None else "*",
                            )
                    except (ConnectionRequired, PermissionError):
                        return DataCheck(refusal=no_access_text(), unjudged=True)
                    if login != session.login:
                        why = (
                            await own_login_gone(db, member_id=direct_run.member_id, conn=conn)
                            if direct_run is not None and session.owner == direct_run.member_id
                            else None
                        )
                        text = (
                            await _told_why(why)
                            if isinstance(why, LoginStands)
                            else no_access_text()
                        )
                        return DataCheck(refusal=text, unjudged=True)
                with as_asked(run_row, asked), _direct.on_a_yes(run_row, carried):
                    return await check_data(
                        db,
                        run=run_row,
                        agent=agent,
                        conn=conn,
                        tool=real,
                        arguments=strip_justification(arguments)[0],
                        session=session,
                    )

            async def _stored_reader(check: DataCheck, real: str, call_key: str | None) -> Reader:
                """Who would read an earlier result of the checked call: nobody
                known without a run or the call's connection, and anybody of
                the caller's own tools, which have none."""
                if toolset is not None:
                    return Reader(None, automatic=True)
                conn = _conn_named(call_key)
                if conn is None or run_row is None:
                    return Reader()
                return await stored_reader(
                    db,
                    check,
                    run=run_row,
                    agent=agent,
                    conn=conn,
                    tool=real,
                    session=session_logins.get(conn.id),
                )

            def _ran_on(call_key: str | None) -> uuid.UUID | None:
                """The login a call just made ran on, where one is known."""
                conn = _conn_named(call_key)
                session = session_logins.get(conn.id) if conn is not None else None
                if conn is None or session is None:
                    return None
                return login_key(conn, session.login)

            async def _apply_data_check(
                decision: Decision, check: DataCheck, call_key: str | None
            ) -> Decision:
                conn = _conn_named(call_key)
                if conn is None or run_row is None:
                    if check.refusal is None or decision.effect is Effect.DENY:
                        return decision
                    return Decision(Effect.DENY, check.refusal, reason_code=DATA_RIGHTS)
                return await apply_check(db, run=run_row, conn=conn, decision=decision, check=check)

            async def _require_login(check: DataCheck, real: str, call_key: str | None) -> None:
                """Fail a call that had no login when it was checked, as the
                other runtimes fail it at the launch: with the reason, asking
                the person to connect. No session is open for it here."""
                if check.may_answer or run_row is None:
                    return
                conn = _conn_named(call_key)
                if conn is None:
                    raise PermissionError(no_access_text())
                # A test run asks nobody.
                await run_mcp_env(db, run=run_row, conn=conn, tool=real, record=not rehearsal)
                raise PermissionError(no_access_text(conn, check.asker))  # connected since

            async def _record_values(
                real: str,
                arguments: dict[str, Any],
                *,
                call_key: str | None,
                tier: RiskTier,
                scopes: dict[str, Any] | None,
                config: dict[str, Any],
                value_spec: dict[str, Any] | None,
                attribute_specs: Sequence[dict[str, Any]],
                data_check: DataCheck,
            ) -> Mapping[tuple[str, str], FieldValue]:
                """What the agent's rules in effect compare of the record this
                connection call acts on, read before the call is decided
                (`oc8.guardrails.lookup`) through the session that
                connection's calls use, by the read tool's real name. No read
                at all when no rule reads a record for the call, or the turn's
                mode refuses it anyway. Audited once
                per call; nothing read reaches the model or the transcript.
                `value_spec` and `attribute_specs` are the ones the call itself
                is gated with, so a read is gated alike. What the asking person
                may not see (`data_check`) is not read for a rule either."""
                if server is None or call_key is None or agent.is_tenant_assistant:
                    return NO_RECORD_VALUES
                if data_check.refusal is not None:
                    return NO_RECORD_VALUES
                routed = isinstance(server, RoutedToolset)
                if not routed and call_key != connection_key:
                    # A single session serves the run's own connection only.
                    return NO_RECORD_VALUES
                if mode_withholds(chat_mode, real, tool_scopes=scopes):
                    # Refused by the turn's mode whatever the record says.
                    return NO_RECORD_VALUES
                right = required_right(real, scopes)
                plan = guardrail_lookup.planned_reads(
                    guardrail_ctx,
                    connection=call_key,
                    tool=real,
                    tier=tier,
                    right=right,
                    arguments=arguments,
                    config=config,
                )
                if not plan:
                    return NO_RECORD_VALUES
                owner = _conn_named(call_key)
                if toolset is None and (
                    owner is None
                    or not await lookups_allowed(
                        db,
                        data_check,
                        agent=agent,
                        conn=owner,
                        reads=guardrail_lookup.read_requests(plan),
                    )
                ):
                    return NO_RECORD_VALUES
                key = call_key

                def _annotations(read_tool: str) -> Mapping[str, Any] | None:
                    shown = (
                        server.advertised(key, read_tool)
                        if isinstance(server, RoutedToolset)
                        else read_tool
                    )
                    listed = next((t for t in tools if t.name == shown), None)
                    return listed.annotations if listed is not None else None

                async def _read(read_tool: str, read_arguments: dict[str, Any]) -> str:
                    # No run files: binary content of a read is never kept
                    # as a file the model could open.
                    with bind_run_files(None):
                        if isinstance(server, RoutedToolset):
                            return await server.call_on(key, read_tool, read_arguments)
                        return await server.call(read_tool, read_arguments)

                values, results = await guardrail_lookup.resolve_record_facts(
                    guardrail_ctx,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    connection=key,
                    tool=real,
                    tier=tier,
                    right=right,
                    arguments=arguments,
                    scopes=scopes,
                    config=config,
                    annotations_of=_annotations,
                    value_spec=value_spec,
                    attribute_specs=attribute_specs,
                    call_read=_read,
                )
                await guardrail_lookup.audit_lookups(
                    db,
                    results,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    run_id=run_id,
                    connection=key,
                    tool=real,
                )
                return values

            def _held_route(
                server: Toolset | None, advertised: str
            ) -> tuple[
                str | None,
                dict[str, Any] | None,
                list[dict[str, Any]],
                dict[str, Any] | None,
                dict[str, Any] | None,
                dict[str, Any],
                str,
            ]:
                """The connection a held call belongs to, and its PEP inputs:
                (call_key, scopes, guardrails, value_spec, focus_spec, config,
                real tool name) -- resolved exactly as the step loop resolves a
                call, so the re-run is decided against the same connection."""
                call_key = connection_key
                scopes = tool_scopes
                guardrails = guardrail_attribute_specs
                per_value = value_spec
                spec = focus_spec
                real = advertised
                if isinstance(server, RoutedToolset):
                    found = server.route(advertised)
                    if found is not None:
                        bundle = server.auth_by_connection.get(found.connection)
                        if isinstance(bundle, _McpAuth):
                            call_key = bundle.connection_key
                            scopes = bundle.tool_scopes
                            guardrails = bundle.guardrail_attribute_specs
                            per_value = bundle.value_spec
                            spec = bundle.focus_spec
                        real = found.tool
                owner = _conn_named(call_key)
                config = (
                    owner.config
                    if owner is not None and isinstance(owner.config, dict)
                    else connection_config
                )
                return call_key, scopes, guardrails, per_value, spec, config, real

            async def _held_verdict(
                advertised: str,
                arguments: dict[str, Any],
                route: tuple[Any, ...],
                stored: Mapping[str, Any],
                direct_view: DirectAccessView,
                held_check: DataCheck,
                held_call: HeldCall,
            ) -> tuple[str, str, Decision, bool]:
                """("run" | "refuse" | "park", why, the PEP's decision) for an
                answered elicitation. `direct_view` is the Copilot's grants
                loaded for THIS call, never the run's first view; `held_check`
                its data rights now: a release withdrawn while the call was
                held refuses it. `held_call`: the call as decisions name it.

                The re-run is a new call -- the answer is merged into its
                arguments -- so it is decided as the step loop decides any call:
                the PEP (frame, narrowing, the active skills' thresholds and
                metrics, the run's mode) and then the B gate, both on the merged
                arguments. One either would hold for a human parks for an
                approval of THIS call; an approval of the call as it was before
                the answer counts only when the signatures are equal.
                """
                call_key, scopes, guardrails, per_value, spec, config, real = route
                # This leg's active skills AND the ones stored with the call.
                guards: list[tuple[float | None, str | None]] = [
                    (g.gt, g.metric)
                    for s in active_skills
                    for g in s.definition.guardrails
                    if g.type == "value_threshold" and g.then == "require_approval"
                ]
                for raw in stored.get("skill_guards") or []:
                    if isinstance(raw, dict):
                        gt = raw.get("gt")
                        guards.append(
                            (
                                float(gt) if isinstance(gt, (int, float)) else None,
                                str(raw["metric"]) if raw.get("metric") else None,
                            )
                        )
                metrics = [metric for _gt, metric in guards if metric]
                held_value_spec = per_value
                if metrics:
                    held_value_spec = dict(per_value or {})
                    held_value_spec["direct_fields"] = [
                        *(held_value_spec.get("direct_fields") or []),
                        *metrics,
                    ]
                auth_held = ToolCall(id="held", name=real, arguments=arguments)
                held_tier = _call_tier(
                    auth_held, scopes=scopes, config=config, advertised=advertised
                )
                held_records = await _record_values(
                    real,
                    arguments,
                    call_key=call_key,
                    tier=held_tier,
                    scopes=scopes,
                    config=config,
                    value_spec=held_value_spec,
                    attribute_specs=guardrails,
                    data_check=held_check,
                )
                decision = _authorize(
                    agent,
                    auth_held,
                    frame=frame,
                    guardrails=guardrail_ctx,
                    tier=held_tier,
                    input_schema=_input_schema(advertised),
                    delegation_depth=task.delegation_depth,
                    connection_key=call_key,
                    tool_scopes=scopes,
                    skill_tool_names=skill_tool_names
                    | frozenset(str(n) for n in stored.get("skill_tool_names") or []),
                    value_spec=held_value_spec,
                    guardrail_attribute_specs=guardrails,
                    recipient_fields=_declared_recipient_fields(config),
                    narrowing=pinned["narrowing"] or {},
                    is_team_lead=bool(pinned["is_team_lead"]),
                    skill_thresholds=tuple(gt for gt, _metric in guards),
                    chat_mode=chat_mode,
                    # Always the connection's tool, whatever core tool shares
                    # its name.
                    routed=True,
                    direct_access=direct_view,
                    record_values=held_records,
                    config=config,
                )
                decision = await _apply_data_check(decision, held_check, call_key)
                verdict = decided.get(held_call) if decided is not None else None
                held_entry = decided.entry(held_call) if decided is not None else {}
                if decision.effect is Effect.DENY:
                    decision = told_why(decision, decided, held_call)
                    return "refuse", decision.reason or "denied", decision, False
                if verdict == "reject":
                    return "refuse", rejection_text(held_entry), decision, False
                # The gate before the park: its refusals (read-before-write, a
                # procedure) come first, as in the step loop.
                gate = _gate(
                    auth_held,
                    scopes=scopes,
                    config=config,
                    connection=call_key,
                    spec=spec,
                    advertised=advertised,
                    direct=direct_view.reaches(call_key),
                    rules_decided=guardrail_runtime.rules_decided(decision),
                )
                waived = (
                    gate.effect == "deny"
                    and gate.rule == "read_before_write"
                    and verdict == "approve"
                    and _open_proof(call_key, held_call, "held")
                )
                if gate.effect == "deny" and not waived:
                    return "refuse", gate.reason or "denied", decision, False
                if decision.effect is Effect.REQUIRE_APPROVAL and verdict != "approve":
                    return "park", decision.reason or "", decision, False
                if gate.effect == "ask" and verdict != "approve":
                    return "park", gate.preview or "", decision, True
                if (
                    decision.effect is Effect.REQUIRE_APPROVAL
                    or gate.effect == "ask"
                    or waived
                    or call_key in direct_view.ended
                    or runs_as_asked(decided, held_call)
                ) and not await _reserve("held", held_call):
                    # None left -- a racing request used it -- so a person is
                    # asked again. Claimed at dispatch, below.
                    return "park", decision.reason or gate.preview or "", decision, True
                if verdict == "approve":
                    # As in the step loop: let through or not, it uses its yes up.
                    await _reserve("held", held_call)
                return "run", "", decision, False

            steps = 0
            step_timings: list[dict[str, Any]] = []
            checkpoint_trace_delta: list[dict[str, Any]] = []
            tokens_since_checkpoint = 0
            wrap_up_due = run_row is not None and wrap_up_applies(run_row.source, run_row.context)
            limit_wrap_up_due = run_row is not None and step_limit_wrap_up_applies(
                run_row.source, run_row.context
            )

            async def _stopped() -> RunResult | None:
                """The interrupted result when the operator (or the person)
                cancelled, else None. Asked at the top of every step and again
                before a wrap-up answer, which is a model call of its own."""
                if cancel_check is None or not await cancel_check():
                    return None
                # Operator cancelled (§7.2). Stop BEFORE the next model call so no
                # further tokens are spent. The task genuinely didn't finish, so
                # it's marked failed; the RUN carries the precise 'interrupted'
                # state + cancellation_kind. pending_runs is carried out: a run
                # cancelled after it already delegated must still publish those
                # legitimately-created sub-runs.
                task.state = "failed"
                await maybe_checkpoint(
                    db,
                    tenant_id=tenant_id,
                    agent_id=agent.id,
                    task_id=task.id,
                    anchor=anchor,
                    tool_trace_delta=checkpoint_trace_delta,
                    tokens_since_checkpoint=tokens_since_checkpoint,
                    force=True,
                    contains_restricted=contains_restricted,
                )
                return RunResult(
                    task.id,
                    agent.id,
                    "interrupted",
                    "Run cancelled by operator.",
                    tool_trace,
                    steps,
                    pending_runs,
                    rendered_components,
                    todos,
                    step_timings,
                    contains_restricted=contains_restricted,
                )

            async def _wrap_up_answer() -> str:
                """One completion without tools on the turn's route (spec
                §11.1): its text is the reply, else the localized line. Booked
                like a step, outside the step budget."""
                said, plain = fallback_terms(run_row.context if run_row is not None else None)
                said = said or task_text
                req_id = uuid.uuid4()
                rec = start_step(steps + 1)
                step_timings.append(rec)
                shaped, _ = mask_observations(
                    messages, step_no=harness.state.step_no, ledger=harness.state.ledger
                )
                try:
                    res = await accumulate_stream(
                        stream_completion_with_fallback(
                            db,
                            router,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            primary=active_route.get("config"),
                            no_config_provider=active_route.get("provider", provider),
                            no_config_model=active_route.get("model", model),
                            messages=wrap_up_messages(
                                shaped,
                                context_window_tokens=harness.caps.context_window_tokens,
                                question_text=fallback_terms(
                                    run_row.context if run_row is not None else None
                                )[0],
                                facts=preamble.web_facts,
                            ),
                            tools=[],
                            params=with_prompt_cache_key(
                                resolved_params,
                                prompt_cache_key(
                                    run_row.context if run_row is not None else None, run_id
                                ),
                            ),
                            request_id=req_id,
                            contains_restricted=contains_restricted,
                            needs_vision=_needs_vision(),
                        ),
                        on_text=_live_token_delta,
                    )
                except Exception:
                    logger.warning("run %s: the wrap-up answer failed", run_id, exc_info=True)
                    await _finish_step_timing(rec, 0)
                    return wrap_up_reply(None, turn_text=said, run_id=run_id, plain=plain)
                await record_usage(
                    db,
                    tenant_id=tenant_id,
                    request_id=req_id,
                    model=res.model,
                    provider=res.provider,
                    tokens_in=res.usage.tokens_in,
                    tokens_out=res.usage.tokens_out,
                    cache_read_tokens=res.usage.cache_read_tokens,
                    cache_write_tokens=res.usage.cache_write_tokens,
                    agent_id=agent.id,
                    department_id=agent.department_id,
                    # Attributed like the step's own call (`_record`).
                    skill_id=active_skills[-1].skill_id if active_skills else None,
                    skill_version_id=(
                        active_skills[-1].skill_version_id if active_skills else None
                    ),
                    creator_id=active_skills[-1].creator_id if active_skills else None,
                    member_id=usage_member,
                )
                note_usage(rec, res.usage, max_tokens=resolved_params.max_tokens)
                await _finish_step_timing(rec, 0)
                return wrap_up_reply(res.text, turn_text=said, run_id=run_id, plain=plain)

            # max_steps is the outer, already-computed closure variable (see
            # _run() above) -- not recomputed here, so the preamble's step
            # budget and this loop's own bound never drift apart. Todo
            # continuation (formerly tracked here as todo_continue_rounds) now
            # runs through stages/d_todo.py's harness stage.
            for steps in range(1, max_steps + 1):
                # The run's token limit and a call repeated without progress
                # stop it before the next model call, the same way the step
                # budget does below -- and the same way the isolated runtime's
                # /step does (oc8.agent.run_limits).
                early_stop = stop_reason(pinned["definition"], step_timings, tool_trace)
                if early_stop is not None and limit_wrap_up_due and run_row is not None:
                    # A chat turn stopped this way still answers, through the
                    # same wrap-up as a turn that ran out of steps.
                    steps -= 1
                    break
                if early_stop is not None:
                    task.state = "done"
                    await maybe_checkpoint(
                        db,
                        tenant_id=tenant_id,
                        agent_id=agent.id,
                        task_id=task.id,
                        anchor=anchor,
                        tool_trace_delta=checkpoint_trace_delta,
                        tokens_since_checkpoint=tokens_since_checkpoint,
                        force=True,
                        contains_restricted=contains_restricted,
                    )
                    await _claude_event(tenant_id, "Stop", _hook_ctx())
                    return RunResult(
                        task.id,
                        agent.id,
                        "done",
                        early_stop,
                        tool_trace,
                        steps - 1,
                        pending_runs,
                        rendered_components,
                        todos,
                        step_timings,
                    )
                # C3: the step stamp on this turn's shaped tool output reads this.
                harness.state.step_no = steps
                if steps == 1 and server is not None and run_id is not None:
                    parked = await db.get(m.AgentRun, run_id)
                    pending = (
                        (parked.context or {}).get("pending_elicitation")
                        if parked is not None and isinstance(parked.context, dict)
                        else None
                    )
                    answers = (
                        [
                            item
                            for item in (parked.context or {}).get("clarifications", [])
                            if isinstance(item, dict) and item.get("answer")
                        ]
                        if parked is not None and isinstance(parked.context, dict)
                        else []
                    )
                    held_tool = str(pending.get("tool") or "") if isinstance(pending, dict) else ""
                    held_route = _held_route(server, held_tool)
                    if (
                        isinstance(pending, dict)
                        and answers
                        and parked is not None
                        and str(pending.get("connection") or "") == (held_route[0] or "")
                    ):
                        tool_name = held_tool
                        # Already merged when it was parked for an approval of
                        # the merged call: the approval matches those exact
                        # arguments, so they are never merged twice.
                        arguments = (
                            dict(pending.get("arguments") or {})
                            if pending.get("merged")
                            else arguments_with_answer(
                                dict(pending.get("arguments") or {}), str(answers[-1]["answer"])
                            )
                        )
                        parked_ctx = dict(parked.context or {})
                        held_owner = _conn_named(held_route[0])
                        held_call = _call_target(
                            server, held_owner, held_route[6], core=False
                        ).call(_call_sig(ToolCall(id="held", name=tool_name, arguments=arguments)))
                        held_asked = runs_as_asked(decided, held_call)
                        held_carried = _carried(held_route[0], held_call)
                        held_view = await _direct_view(held_asked, held_carried)
                        held_check = await _data_check(
                            held_route[6], arguments, held_route[0], held_asked, held_carried
                        )
                        effect, why, held_decision, held_gate_ok = await _held_verdict(
                            tool_name,
                            arguments,
                            held_route,
                            pending,
                            held_view,
                            held_check,
                            held_call,
                        )
                        # The verdict may have spent a waiver (an atomic write
                        # to this very context): re-read, or the whole-context
                        # assignment below would overwrite it.
                        parked_ctx = dict(parked.context or {})
                        held_direct = direct_run is not None and held_view.reaches(held_route[0])
                        held_nudge = False
                        held_overview: str | None = None
                        held_cite: str | None = None
                        left = await _own_login_left(
                            held_decision, view=held_view, call_key=held_route[0], call=held_call
                        )
                        if left is not held_decision:
                            effect, why, held_decision = "refuse", left.reason, left
                        if held_direct and effect != "refuse":
                            checked = await _direct_right_check(
                                held_decision,
                                view=held_view,
                                call_key=held_route[0],
                                owner=_conn_named(held_route[0]),
                                right=required_right(held_route[6], held_route[1]),
                            )
                            if checked.effect is Effect.DENY:
                                effect, why = "refuse", checked.reason or "denied"
                            elif effect == "park" and held_route[0] in held_view.ended:
                                # The access has ended: nobody is asked anew.
                                effect, why = "refuse", _APPROVAL_USED
                        if effect == "park" and (
                            waits := await _already_waits(
                                held_route[6], arguments, held_owner, _session_login(held_route[0])
                            )
                        ):
                            effect, why = "refuse", waits
                        # Audited like any call: the held re-run is a new one.
                        await append_event(
                            db,
                            tenant_id=tenant_id,
                            actor_type="agent",
                            actor_id=agent.id,
                            category="tool_action",
                            action=f"tool.call:{tool_name}",
                            resource={"tool": tool_name, "arguments": arguments, **audit_link},
                            decision={
                                "run": "allow",
                                "refuse": "deny",
                                "park": "require_approval",
                            }[effect],
                            reason=why or None,
                            originating_operator=originating_operator,
                        )
                        if effect == "park":
                            held_terms = (
                                await _direct_hold_terms(held_route[0], held_decision, tool_name)
                                if held_direct
                                else None
                            )
                            held_ar = await raise_approval(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                task_id=task.id,
                                action_type="tool_send",
                                title=(
                                    held_terms[0]
                                    if held_terms is not None
                                    else f"{agent.name} wants to call {tool_name}"
                                ),
                                detail=why,
                                payload={
                                    "tool": tool_name,
                                    "arguments": arguments,
                                    "justification": "",
                                    "preview": why,
                                    # Never the core tool of that name.
                                    **_card_connection(held_owner, core=False),
                                    **({"run_id": str(run_id)} if run_id is not None else {}),
                                    **(await _held_file_terms(tool_name, arguments)),
                                    **(
                                        {
                                            "read_before_write_ok": True,
                                            "gate_connection": held_route[0] or "oc8",
                                        }
                                        if held_gate_ok
                                        else {}
                                    ),
                                    **(held_terms[1] if held_terms is not None else {}),
                                },
                                **(held_terms[2] if held_terms is not None else {}),
                            )
                            parked_ctx["pending_elicitation"] = {
                                **pending,
                                "arguments": arguments,
                                "merged": True,
                            }
                            parked.context = parked_ctx
                            await publish_created(db, held_ar)
                            task.state = "waiting_for_approval"
                            # Not over a pause or stop somebody made during the run: the
                            # executor no longer holds the agent row (oc8.runtime.agent_status).
                            await settle_agent_status(db, agent, "waiting_for_approval")
                            return RunResult(
                                task.id,
                                agent.id,
                                "waiting_for_approval",
                                why,
                                tool_trace,
                                0,
                                pending_runs,
                                rendered_components,
                                todos,
                                step_timings,
                                contains_restricted=contains_restricted,
                            )
                        # The same replay-safety as the step loop's dispatch
                        # (B9), keyed on the merged call: an identical later
                        # call -- which the run-long approval would also let
                        # through -- gets this result back instead of acting
                        # twice, and so does a re-run after a crash.
                        held_tc = ToolCall(id="held", name=tool_name, arguments=arguments)
                        held_writes = required_right(held_route[6], held_route[1]) != "read"
                        held_offer = next((t for t in _offered() if t.name == tool_name), None)
                        held_idempotent = (
                            held_offer is not None
                            and held_offer.annotations is not None
                            and held_offer.annotations.get("idempotentHint") is True
                        )
                        replayed = (
                            await replay_for(
                                db,
                                tenant_id=tenant_id,
                                task_id=task.id,
                                tc=held_tc,
                                connection_id=_conn_id(held_route[0]),
                                # Without a login nothing was judged: no
                                # earlier answer either.
                                writes=held_writes and held_check.may_answer,
                                reader=await _stored_reader(
                                    held_check, held_route[6], held_route[0]
                                ),
                                idempotent=held_idempotent,
                                approval=_yes("held", held_call),
                            )
                            if effect == "run"
                            else None
                        )
                        held_started_at = dt.datetime.now(dt.UTC)
                        held_hold = (
                            await reserve_usage(
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool_key=held_route[0],
                                limits=(
                                    _granted_limits(
                                        held_view,
                                        held_route[0],
                                        held_route[6],
                                        config=held_route[5],
                                        arguments=arguments,
                                    )
                                    if held_direct
                                    else _limits(
                                        held_route[0],
                                        held_route[6],
                                        tier=_call_tier(
                                            ToolCall(
                                                id="held", name=held_route[6], arguments=arguments
                                            ),
                                            scopes=held_route[1],
                                            config=held_route[5],
                                            advertised=tool_name,
                                        ),
                                        right=required_right(held_route[6], held_route[1]),
                                        config=held_route[5],
                                        arguments=arguments,
                                    )
                                ),
                            )
                            if effect == "run" and replayed is None
                            else None
                        )
                        # Whether the call went out (or its earlier answer was
                        # replayed): only then is there a result to audit. A
                        # usage refusal or an approval lost to a racing request
                        # never reached the tool.
                        held_dispatched = replayed is not None
                        held_created_nothing = False
                        held_sim: Simulated | None = None
                        if effect == "refuse":
                            finished = f"ERROR: {why}"
                        elif replayed is not None:
                            finished = replayed
                        elif held_hold is not None and held_hold.refusal is not None:
                            await record_limit_refusal(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool=tool_name,
                                arguments=arguments,
                                refusal=held_hold.refusal,
                                link=audit_link,
                                originating_operator=originating_operator,
                            )
                            finished = held_hold.refusal
                        elif rehearsal:
                            # A rehearsal never parks; should a held call reach
                            # one anyway, it is not run.
                            if held_hold is not None:
                                await held_hold.settle(succeeded=False)
                            held_sim = human_wait("approval")
                            finished = held_sim.output
                        elif held_check.may_answer and not await _claim_at_dispatch(
                            "held", held_call, parked_ctx
                        ):
                            # Claimed just before it runs, after everything
                            # that may still refuse it; lost to a racing
                            # request, it does not run.
                            if held_hold is not None:
                                await held_hold.settle(succeeded=False)
                            finished = f"ERROR: {_APPROVAL_USED}"
                        else:
                            held_reached = True
                            held_dispatched = True
                            try:
                                await _require_login(held_check, held_route[6], held_route[0])
                                finished = await server.call(tool_name, arguments)
                                await record_for(
                                    db,
                                    tenant_id=tenant_id,
                                    task_id=task.id,
                                    tc=held_tc,
                                    connection_id=_conn_id(held_route[0]),
                                    writes=held_writes,
                                    output=finished,
                                    idempotent=held_idempotent,
                                    account=_ran_on(held_route[0]),
                                    approval=_yes("held", held_call),
                                )
                            except ElicitationNeeded as exc:
                                parked_ctx["pending_elicitation"] = {
                                    "connection": held_route[0] or "",
                                    "tool": tool_name,
                                    "arguments": arguments,
                                    "question": exc.message,
                                    "claimed": pending.get("claimed") or [],
                                    "skill_guards": pending.get("skill_guards") or [],
                                    "skill_tool_names": pending.get("skill_tool_names") or [],
                                }
                                parked.context = parked_ctx
                                if held_hold is not None:
                                    await held_hold.settle(succeeded=False)
                                messages.append(
                                    NeutralMessage(
                                        role="user",
                                        content=(
                                            f"The same call {tool_name} still needs an "
                                            f"answer:\n{exc.message}"
                                        ),
                                    )
                                )
                                task.state = "waiting_for_input"
                                return RunResult(
                                    task.id,
                                    agent.id,
                                    "waiting_for_input",
                                    exc.message,
                                    tool_trace,
                                    0,
                                    pending_runs,
                                    rendered_components,
                                    todos,
                                    step_timings,
                                    contains_restricted=contains_restricted,
                                )
                            except Exception as exc:
                                finished = f"ERROR: {exc}"
                                held_reached = not (
                                    not held_check.may_answer or never_reached_the_tool(exc)
                                )
                                held_created_nothing = not held_check.may_answer or changed_nothing(
                                    exc
                                )
                            if held_hold is not None:
                                # Reached the tool: counts, even if it failed.
                                await held_hold.settle(succeeded=held_reached)
                            await touches.note_touch(
                                db,
                                run=run_row,
                                conn=_conn_named(held_route[0]),
                                login=_ran_on(held_route[0]),
                                tool=held_route[6],
                                arguments=arguments,
                                result=finished,
                            )
                            if held_direct and run_row is not None:
                                # Ran through the grant: audited and counted
                                # like the step loop's direct calls.
                                held_nudge = await _direct.note_direct_action(
                                    db,
                                    run=run_row,
                                    tool_key=held_route[0] or "",
                                    tool=held_route[6],
                                    succeeded=not finished.startswith("ERROR:"),
                                    own=held_route[0] in held_view.own,
                                )
                        if effect == "run" and not finished.startswith("ERROR:"):
                            held_overview = await overviews.overview_for(
                                db,
                                run=run_row,
                                agent=agent,
                                conn=_conn_named(held_route[0]),
                                login=_ran_on(held_route[0]),
                                tool=held_route[6],
                                arguments=arguments,
                                result=finished,
                                ctx=parked_ctx,
                            )
                            # Linked like any tool result (the replay record
                            # above stays raw), so the answered call's records
                            # carry oc8_url too.
                            finished, held_issued = await enrich_and_remember(
                                db,
                                tenant_id=tenant_id,
                                scope=links_scope,
                                ctx=await _link_ctx(held_route[0]),
                                tool_name=held_route[6],
                                arguments=arguments,
                                output=finished,
                            )
                            finished, held_cite = await number_records(
                                db,
                                run=run_row,
                                conn=_conn_named(held_route[0]),
                                login=_ran_on(held_route[0]),
                                check=held_check,
                                tool=held_route[6],
                                arguments=arguments,
                                output=finished,
                                issued=held_issued,
                                ctx=parked_ctx,
                            )
                            if held_issued and held_writes:
                                await note_approved_result(
                                    db,
                                    tenant_id=tenant_id,
                                    task_id=task.id,
                                    tool_names=(tool_name, held_route[6]),
                                    arguments=arguments,
                                    urls=held_issued,
                                )
                        messages.append(
                            NeutralMessage(
                                role="user",
                                content=(
                                    f"The same call {tool_name} finished with the "
                                    f"operator's answer:\n"
                                    f"{overviews.with_overview(finished, held_cite, held_overview)}"
                                ),
                            )
                        )
                        if held_nudge:
                            messages.append(
                                NeutralMessage(role="user", content=_direct.DIRECT_ACTION_NUDGE)
                            )
                        if held_created_nothing or not held_dispatched:
                            # What the call claimed before it asked.
                            await give_back_created(
                                db,
                                tenant_id=tenant_id,
                                run_id=run_id,
                                taken=pending_claims(pending),
                            )
                        reserved.pop("held", None)  # claimed if it ran; free again if not
                        held_entry: dict[str, Any] = {
                            "tool": tool_name,
                            "arguments": arguments,
                            "result": str(finished)[:300],
                            "step": 0,
                            "connection": held_route[0],
                            "state": call_state_for(str(finished), dispatched=held_dispatched),
                        }
                        if (held_id := message_id_of(str(finished))) is not None:
                            held_entry[MESSAGE_ID_KEY] = held_id
                        if held_dispatched and held_created_nothing:
                            held_entry[CHANGED_NOTHING_KEY] = True
                        if held_sim is not None:
                            held_entry = mark_simulated({**held_entry, "state": "done"}, held_sim)
                        tool_trace.append(held_entry)
                        if held_dispatched:
                            # With the trace entry, so call and result commit together.
                            await audit_tool_result(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool=tool_name,
                                link=audit_link,
                                connection=held_route[0],
                                ok=not str(finished).startswith("ERROR:"),
                                duration_ms=int(
                                    (dt.datetime.now(dt.UTC) - held_started_at).total_seconds()
                                    * 1000
                                ),
                                originating_operator=originating_operator,
                            )
                        if held_direct and direct_run is not None:
                            # Run log: whom the Copilot acted for (§8).
                            tool_trace[-1]["actingMember"] = str(direct_run.member_id)
                        await _live_tool_call(tool_trace[-1])
                        parked_ctx.pop("pending_elicitation", None)
                        parked.context = parked_ctx
                if not session_state["started"]:
                    await _claude_event(
                        tenant_id,
                        "SessionStart",
                        session_start(prompt=task_text, **_hook_ctx()),
                    )
                    session_state["started"] = True
                if (stopped := await _stopped()) is not None:
                    return stopped
                # Operator chat (§ live steering): drain any messages an operator
                # sent to this running agent and inject them as user turns, so the
                # agent sees the question on its next step and answers inline
                # without derailing the task. Same READ COMMITTED cross-transaction
                # pattern as cancel_check -- a light poll of an unlocked table.
                if inbox_check is not None:
                    for operator_msg in await inbox_check():
                        messages.append(NeutralMessage(role="user", content=operator_msg))
                        await record_activity(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            status="info",
                            message=f"💬 Operator: {operator_msg}",
                        )
                # Run inputs (spec §3.2): written by the person the run acts for,
                # or a manager for an autonomous run; consumed once, in order,
                # here at the step boundary -- in their own short transaction,
                # never this run-long one (see take_run_inputs for why that
                # loses nothing if this step dies after it).
                if run_id is not None:
                    from oc8.runtime.run_inputs import (
                        format_input_message,
                        publish_inputs_consumed,
                        take_run_inputs,
                    )

                    consumed_inputs = await take_run_inputs(
                        tenant_id, run_id=run_id, step=harness.state.step_no, probe=db
                    )
                    for item in consumed_inputs:
                        if run_row is not None:
                            await record_text_author(db, run_row, item.author_member_id)
                        messages.append(
                            NeutralMessage(
                                role="user",
                                content=format_input_message(item.author_name, item.text),
                            )
                        )
                    await publish_inputs_consumed(
                        tenant_id, run_id=run_id, consumed=consumed_inputs
                    )
                    if run_row is not None and door == "web":
                        door = await rights_door(db, run_row)
                        if door != "web":
                            edition = await _edition()
                            web_consent = await web_consent_now(db, run_row, harness.state)

                ledger_hash = ledger_fingerprint(harness.state.ledger)
                if ledger_hash != harness.state.ledger_sent_hash:
                    messages.append(
                        NeutralMessage(
                            role="user",
                            content=render_ledger_block(harness.state.ledger),
                        )
                    )
                    harness.state.ledger_sent_hash = ledger_hash

                await _claude_event(
                    tenant_id,
                    "UserPromptSubmit",
                    user_prompt_submit(prompt=task_text, **_hook_ctx()),
                )

                resolved_tools = _offered()
                raw_notes = connection_config.get("tool_notes")
                tool_notes = raw_notes if isinstance(raw_notes, dict) else None
                single_routes = (
                    {tool.name: [connection_key, tool.name] for tool in tools}
                    if connection_key
                    else {}
                )
                required = [
                    req.tool for skill in active_skills for req in skill.definition.requires_tools
                ]
                resolved_tools, catalog = select_completion_tools(
                    resolved_tools,
                    # Edition tools are core-owned too: kept inline, never
                    # deferred to the find_tools catalog.
                    control_names=CONTROL_TOOL_NAMES | edition.names,
                    skill_names=skill_tool_names,
                    mission=task_text,
                    skill_texts=[s.definition.instruction for s in active_skills],
                    pinned=list(harness.state.pinned_tools),
                    tool_list_may_change=harness.caps.tool_list_may_change,
                    mcp_connection=connection_key,
                    tool_notes=tool_notes,
                    find_tools=FIND_TOOLS,
                    procedure_texts=_procedure_texts(active_skills),
                    connection_by_tool=connection_by_tool(single_routes),
                    allowed_connections=allowed_connections_for_skills(single_routes, required),
                )
                harness.state.tool_catalog = catalog
                if auto_cfg is not None:
                    route_error: AutoRouterError | None = None
                    routed_cfg: m.ModelConfig | None = None

                    async def _route_to_tier(
                        msgs: list[NeutralMessage],
                        routing_cfg: m.ModelConfig = auto_cfg,
                        offered: list[NeutralTool] = resolved_tools,
                    ) -> m.ModelConfig:
                        cfg, _decision = await resolve_auto_config(
                            db,
                            routing_cfg,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            run=run_row,
                            agent=agent,
                            messages=msgs,
                            tools=offered,
                            turn_text=route_turn_text,
                            attached_chars=route_attached_chars,
                            use_affinity=route_affinity,
                            needs_vision=_needs_vision_of(msgs),
                            contains_restricted=contains_restricted,
                        )
                        return cfg

                    try:
                        routed_cfg = await _route_to_tier(messages)
                    except AutoRouterError as exc:
                        route_error = exc
                        # Is it the images the agent viewed? Route again
                        # without them: when a tier takes that, vision was the
                        # reason, and each becomes a note the model reads (an
                        # error, never a silent drop). Otherwise the run fails
                        # with the router's own reason, the messages untouched.
                        without = list(messages)
                        if (
                            _needs_vision_of(messages)
                            and view_images.drop_viewed_image_parts(
                                without, view_images.NO_VISION_TIER
                            )
                            and not _needs_vision_of(without)
                        ):
                            try:
                                routed_cfg = await _route_to_tier(without)
                            except AutoRouterError as again:
                                route_error = again
                            else:
                                messages[:] = without
                    if routed_cfg is None:
                        task.state = "failed"
                        await record_activity(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            status="warning",
                            message=f"{agent.name}: auto router misconfigured: {route_error}",
                        )
                        return RunResult(
                            task.id,
                            agent.id,
                            "failed",
                            f"Auto model router misconfigured: {route_error}",
                            tool_trace,
                            steps,
                            pending_runs,
                            rendered_components,
                            todos,
                            step_timings,
                            contains_restricted=contains_restricted,
                        )
                    model_config = routed_cfg
                    provider = model_config.provider
                    model = model_config.model
                    model_locality = model_config.locality
                active_route["config"] = model_config
                active_route["provider"] = provider
                active_route["model"] = model
                resolved_params = resolve_params(
                    model_config, agent=agent, definition=pinned["definition"]
                )
                # Must match what fallback.py's own base_url resolution will
                # actually send for this provider (params override, else the
                # tenant's bound credential) -- a cache key that ignores the
                # real base_url would treat two different openai_compatible
                # endpoints sharing a model name as the same request.
                resolved_base_url = (
                    (model_config.params or {}).get("base_url")
                    if model_config is not None
                    else None
                ) or await resolve_model_base_url(
                    db,
                    tenant_id=tenant_id,
                    provider=provider,
                    credential_id=model_config.credential_id if model_config is not None else None,
                )

                async def _complete(
                    sampling_params: ModelParams,
                    req_id: uuid.UUID,
                    msgs: list[NeutralMessage],
                    *,
                    tls: list[NeutralTool] = resolved_tools,
                    publish: bool = True,
                    timing: StreamTiming | None = None,
                    is_answer: bool = True,
                ) -> Any:
                    return await accumulate_stream(
                        stream_completion_with_fallback(
                            db,
                            router,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            primary=active_route["config"],
                            no_config_provider=active_route["provider"],
                            no_config_model=active_route["model"],
                            messages=msgs,
                            tools=tls,
                            params=sampling_params,
                            request_id=req_id,
                            contains_restricted=contains_restricted,
                            needs_vision=_needs_vision(),
                        ),
                        on_text=_live_token_delta if publish else None,
                        on_reasoning=_live_reasoning_delta if publish else None,
                        timing=timing,
                        is_answer=is_answer,
                    )

                async def _record(res: Any, req_id: uuid.UUID) -> None:
                    await record_usage(
                        db,
                        tenant_id=tenant_id,
                        request_id=req_id,
                        model=res.model,
                        provider=res.provider,
                        tokens_in=res.usage.tokens_in,
                        tokens_out=res.usage.tokens_out,
                        cache_read_tokens=res.usage.cache_read_tokens,
                        cache_write_tokens=res.usage.cache_write_tokens,
                        agent_id=agent.id,
                        department_id=agent.department_id,
                        skill_id=active_skills[-1].skill_id if active_skills else None,
                        skill_version_id=(
                            active_skills[-1].skill_version_id if active_skills else None
                        ),
                        creator_id=active_skills[-1].creator_id if active_skills else None,
                        member_id=usage_member,
                    )

                async def _compact(sampling_params: ModelParams = resolved_params) -> None:
                    nonlocal tokens_since_checkpoint
                    summary_request_id = uuid.uuid4()
                    summary_messages = [
                        *messages,
                        NeutralMessage(role="user", content=compaction_instruction()),
                    ]
                    summary_result = await _complete(
                        sampling_params,
                        summary_request_id,
                        summary_messages,
                        publish=False,
                        is_answer=False,
                    )
                    await _record(summary_result, summary_request_id)
                    tokens_since_checkpoint += (
                        summary_result.usage.tokens_in + summary_result.usage.tokens_out
                    )
                    messages[:] = rebuild_transcript(
                        messages,
                        summary=summary_result.text,
                        ledger_block=render_ledger_block(harness.state.ledger),
                        skill_blocks=[_instruction_for(skill, harness) for skill in active_skills],
                    )
                    harness.state.compactions += 1
                    harness.state.last_compacted_step = harness.state.step_no
                    harness.state.ledger_sent_hash = ledger_fingerprint(harness.state.ledger)

                if should_compact(harness.state, harness.caps):
                    await _compact()

                request_id = uuid.uuid4()
                resolved_messages, harness.state.masked = mask_observations(
                    messages,
                    step_no=harness.state.step_no,
                    ledger=harness.state.ledger,
                )

                step_rec = start_step(steps)
                if not step_timings:
                    note_prepare(
                        step_rec,
                        prepare_ms=int((time.monotonic() - run_started) * 1000),
                        phases=preamble.prepare_ms,
                    )
                step_timings.append(step_rec)
                live_step["no"] = steps
                step_probe = StreamTiming()

                async def _cache_lookup(
                    msgs: list[NeutralMessage],
                    *,
                    base_url: str | None = resolved_base_url,
                    tls: list[NeutralTool] = resolved_tools,
                    sampling_params: ModelParams = resolved_params,
                ) -> tuple[str | None, Any]:
                    return await cache_flow.lookup(
                        department=department,
                        tenant_id=tenant_id,
                        department_id=agent.department_id,
                        provider=active_route["provider"],
                        model=active_route["model"],
                        base_url=base_url,
                        messages=msgs,
                        tools=tls,
                        params=sampling_params,
                        contains_restricted=contains_restricted,
                    )

                key, cached_result = await _cache_lookup(resolved_messages)

                overflow_retried = False

                async def _complete_with_overflow_retry(
                    sampling_params: ModelParams,
                    req_id: uuid.UUID,
                    *,
                    step_probe: StreamTiming = step_probe,
                ) -> tuple[Any, uuid.UUID]:
                    nonlocal key, resolved_messages, overflow_retried
                    stamped = with_prompt_cache_key(
                        sampling_params,
                        prompt_cache_key(run_row.context if run_row is not None else None, run_id),
                    )
                    try:
                        return (
                            await _complete(
                                stamped,
                                req_id,
                                resolved_messages,
                                timing=step_probe,
                            ),
                            req_id,
                        )
                    except Exception as exc:
                        if overflow_tokens(str(exc)) is None:
                            raise
                        if overflow_retried or already_compacted_this_step(harness.state):
                            raise
                        overflow_retried = True
                        await _compact()
                        resolved_messages, harness.state.masked = mask_observations(
                            messages,
                            step_no=harness.state.step_no,
                            ledger=harness.state.ledger,
                        )
                        key, _ = await _cache_lookup(resolved_messages)
                        retry_request_id = uuid.uuid4()
                        return (
                            await _complete(
                                stamped,
                                retry_request_id,
                                resolved_messages,
                                timing=step_probe,
                            ),
                            retry_request_id,
                        )

                # Set once the model went silent this step: nothing more is
                # asked of it this turn (no second ask, no cascade check, no
                # wrap-up), each of which would be the same wait again.
                model_silent = False
                if cached_result is not None:
                    result = cached_result
                    note_model(step_rec, model_wait_ms=0, ttft_ms=None)
                    await record_usage(
                        db,
                        tenant_id=tenant_id,
                        request_id=request_id,
                        model=result.model,
                        provider=result.provider,
                        tokens_in=0,
                        tokens_out=0,
                        agent_id=agent.id,
                        department_id=agent.department_id,
                        skill_id=active_skills[-1].skill_id if active_skills else None,
                        skill_version_id=(
                            active_skills[-1].skill_version_id if active_skills else None
                        ),
                        creator_id=active_skills[-1].creator_id if active_skills else None,
                        cache_hit=True,
                        saved_tokens_in=result.usage.tokens_in,
                        saved_tokens_out=result.usage.tokens_out,
                        member_id=usage_member,
                    )
                else:

                    async def _apply_auto_escalation(
                        reason: str,
                        msgs: list[NeutralMessage] = resolved_messages,
                        tls: list[NeutralTool] = resolved_tools,
                    ) -> bool:
                        """Bump tier and refresh the concrete target. True if it changed."""
                        nonlocal model_config, provider, model, model_locality, resolved_params
                        if auto_cfg is None:
                            return False
                        bumped = await escalate_auto_router(
                            db,
                            auto_cfg,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            run=run_row,
                            agent=agent,
                            reason=reason,
                            messages=msgs,
                            tools=tls,
                            turn_text=route_turn_text,
                            attached_chars=route_attached_chars,
                            use_affinity=route_affinity,
                            needs_vision=_needs_vision(),
                            contains_restricted=contains_restricted,
                        )
                        if bumped is None:
                            return False
                        model_config, _decision = bumped
                        provider = model_config.provider
                        model = model_config.model
                        model_locality = model_config.locality
                        # The pinned definition, as on the first resolution:
                        # it carries the chat's reasoning level and the agent's
                        # pinned sampling, which the live row does not.
                        resolved_params = resolve_params(
                            model_config, agent=agent, definition=pinned["definition"]
                        )
                        active_route["config"] = model_config
                        active_route["provider"] = provider
                        active_route["model"] = model
                        return True

                    async def _given_up(
                        exc: StreamEndedEarly, asked_at: float, msgs: list[NeutralMessage]
                    ) -> Any:
                        """The step an abandoned stream stands for on a chat
                        turn; a run nobody waits for fails as it did on a
                        timeout, with what the call used booked first."""
                        nonlocal model_silent
                        if not wrap_up_due:
                            usage = abandoned_usage(exc, msgs)
                            if usage is not None:
                                await _record(
                                    no_answer(
                                        *abandoned_model(
                                            exc, active_route["provider"], active_route["model"]
                                        ),
                                        usage,
                                    ),
                                    uuid.uuid4(),
                                )
                            raise exc
                        result, model_silent, live_note = given_up_step(
                            exc,
                            provider=active_route["provider"],
                            model=active_route["model"],
                            messages=msgs,
                            turn_text=route_turn_text,
                            waited_s=_clock() - asked_at,
                            stall_seconds=settings.model_stream_stall_seconds,
                        )
                        if live_note:
                            # The live view has the text; it gets the line too.
                            await _live_token_delta(live_note)
                        return result

                    asked_at = _clock()
                    try:
                        result, request_id = await _complete_with_overflow_retry(
                            resolved_params,
                            request_id,
                        )
                    except StreamEndedEarly as exc:
                        # The provider closed before answering and the
                        # fallback chain is spent: for a chat turn this is an
                        # empty step, asked again just below -- unless the
                        # provider is plainly not answering (`_given_up`).
                        result = await _given_up(exc, asked_at, resolved_messages)
                    except Exception:
                        # Retry exhaustion / hard provider failure: one-way escalate
                        # and retry once on a stronger tier when Auto is configured.
                        if auto_cfg is None or not await _apply_auto_escalation("retry_exhaustion"):
                            raise
                        request_id = uuid.uuid4()
                        result, request_id = await _complete_with_overflow_retry(
                            resolved_params,
                            request_id,
                        )
                    await _record(result, request_id)
                    step_budget = resolved_params.max_tokens
                    note_usage(step_rec, result.usage, max_tokens=step_budget)
                    if not result.tool_calls:
                        result.tool_calls = _salvage_tool_calls(result.text, _offered())
                    retry_params = bumped_for_length_retry(resolved_params, provider=provider)
                    if (
                        truncated_without_answer(result)
                        # Already at the provider's cap: a retry could only
                        # fail the same way again.
                        and retry_params.max_tokens > resolved_params.max_tokens
                    ):
                        # A reasoning-capable model can spend its whole completion
                        # budget on hidden reasoning and hit max_tokens before
                        # writing anything visible -- length-truncation with
                        # nothing produced is never a real stop. One retry with
                        # double the budget, before this silently reads as "the
                        # agent finished" with nothing actually done.
                        retry_request_id = uuid.uuid4()
                        result, retry_request_id = await _complete_with_overflow_retry(
                            retry_params,
                            retry_request_id,
                        )
                        await _record(result, retry_request_id)
                        step_budget = retry_params.max_tokens
                        note_usage(step_rec, result.usage, max_tokens=step_budget)
                        if not result.tool_calls:
                            result.tool_calls = _salvage_tool_calls(result.text, _offered())
                    # Phase-2 cascade: heuristic or cheap self-check, then escalate once.
                    if (
                        auto_cfg is not None
                        and not model_silent
                        and not cascade_flag["attempted"]
                        and cascade_verify_enabled(auto_cfg)
                        and not result.tool_calls
                        and model_config is not None
                    ):
                        cascade_flag["attempted"] = True
                        verdict = await cascade_should_escalate(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            answer=result.text,
                            messages=resolved_messages,
                            verifier_config=model_config,
                            contains_restricted=contains_restricted,
                        )
                        if verdict.escalate and await _apply_auto_escalation(
                            f"cascade_verify:{verdict.via}"
                        ):
                            cascade_flag["escalated"] = True
                            # A rehearsal teaches the router nothing.
                            if not rehearsal:
                                record_preference_label(
                                    auto_cfg,
                                    messages=resolved_messages,
                                    needs_strong=True,
                                    source=f"cascade:{verdict.via}",
                                    turn_text=route_turn_text,
                                )
                            cascade_request_id = uuid.uuid4()
                            result, cascade_request_id = await _complete_with_overflow_retry(
                                resolved_params,
                                cascade_request_id,
                            )
                            await _record(result, cascade_request_id)
                            step_budget = resolved_params.max_tokens
                            note_usage(step_rec, result.usage, max_tokens=step_budget)
                            if not result.tool_calls:
                                result.tool_calls = _salvage_tool_calls(result.text, _offered())
                    if (
                        wrap_up_due
                        and not model_silent
                        and not harness.state.empty_step_retried
                        and is_empty_step(result)
                    ):
                        # A chat turn's step wrote nothing and called nothing
                        # (empty-answer round): asked once more, tools still
                        # offered, so a question that needs one can call it.
                        # Empty again, the wrap-up below answers.
                        harness.state.empty_step_retried = True
                        if (stopped := await _stopped()) is not None:
                            return stopped
                        empty_request_id = uuid.uuid4()
                        asked_at = _clock()
                        try:
                            result, empty_request_id = await _complete_with_overflow_retry(
                                resolved_params,
                                empty_request_id,
                            )
                        except StreamEndedEarly as exc:
                            result = await _given_up(exc, asked_at, resolved_messages)
                            if result.usage.tokens_in or result.usage.tokens_out:
                                await _record(result, empty_request_id)
                        else:
                            await _record(result, empty_request_id)
                            note_usage(step_rec, result.usage, max_tokens=step_budget)
                        if not result.tool_calls:
                            result.tool_calls = _salvage_tool_calls(result.text, _offered())
                    if not model_silent:
                        # Never an abandoned call's stand-in or half answer.
                        await cache_flow.store_if_matching(
                            key, result, provider=provider, model=model
                        )
                    note_reasoning(step_rec, result.reasoning, dropped=result.reasoning_dropped)
                    note_model(
                        step_rec,
                        model_wait_ms=step_probe.model_wait_ms,
                        ttft_ms=step_probe.ttft_ms,
                    )
                harness.state.last_prompt_tokens = (
                    result.usage.tokens_in
                    if result.usage.tokens_in > 0
                    else prompt_token_fallback(resolved_messages)
                )

                tokens_since_checkpoint += result.usage.tokens_in + result.usage.tokens_out

                if not result.tool_calls:
                    result.tool_calls = _salvage_tool_calls(result.text, _offered())
                # Before anything is booked against a call id: a reused one is
                # renamed, here and in what the model sees.
                unique_call_ids(result.tool_calls, seen_call_ids)
                # A file named by its name is pinned to its id before the call
                # is decided or held: its approval names one file, never
                # whatever carries the name when it runs. A name naming no file
                # (or several), and any reference that does not resolve to a
                # file this run may use (a workspace path, another run's id),
                # is refused below, before anything is held.
                file_refusals: dict[str, str] = {}
                if result.tool_calls:
                    offered_files = {
                        t.name: decode_file_paths(list(t.file_arguments))
                        for t in _offered()
                        if t.file_arguments
                    }
                    for _file_tc in result.tool_calls:
                        _paths = offered_files.get(_file_tc.name)
                        if not _paths:
                            continue
                        try:
                            _file_tc.arguments = await pin_and_check_file_arguments(
                                _file_tc.arguments, _paths, current_run_files()
                            )
                            if run_row is not None:
                                await inherit_from_files(
                                    db, run_row, file_ids_of(_file_tc.arguments, _paths)
                                )
                        except FileReferenceError as exc:
                            file_refusals[_file_tc.id] = str(exc)

                if not result.tool_calls:
                    await _finish_step_timing(step_rec, 0)
                    # The model declined the request (HTTP 200, "refusal"):
                    # whatever it wrote before that is not an answer, and
                    # asking again would only be declined again.
                    refused = result.stop_reason == "refusal"
                    # A chat turn cut off without an answer is answered by
                    # the wrap-up below instead of failing (empty-answer round).
                    if refused or (truncated_without_answer(result) and not wrap_up_due):
                        # Truncated even after the retry above -- the model
                        # never produced an answer or a tool call, so this must
                        # never read as "done" (a genuine finish always has at
                        # least the short summary system_prompt requires).
                        task.state = "failed"
                        await record_activity(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            status="warning",
                            message=(
                                f"{agent.name}: the model declined the request"
                                if refused
                                else f"{agent.name}: the model used its whole answer budget "
                                "without producing an answer"
                            ),
                        )
                        await maybe_checkpoint(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            task_id=task.id,
                            anchor=anchor,
                            tool_trace_delta=checkpoint_trace_delta,
                            tokens_since_checkpoint=tokens_since_checkpoint,
                            force=True,
                            contains_restricted=contains_restricted,
                        )
                        await _claude_event(tenant_id, "Stop", _hook_ctx())
                        return RunResult(
                            task.id,
                            agent.id,
                            "failed",
                            refusal_message()
                            if refused
                            else budget_exhausted_message(
                                int(step_rec.get("max_tokens") or resolved_params.max_tokens)
                            ),
                            tool_trace,
                            steps,
                            pending_runs,
                            rendered_components,
                            todos,
                            step_timings,
                            contains_restricted=contains_restricted,
                        )

                    open_todos = [t for t in todos if t.get("status") != "completed"]
                    # Only a run that owes a result looks for it, with a fresh
                    # read: submit_result merged it into the run after run_row
                    # was loaded. Every other run skips the read.
                    result_missing = False
                    if run_id is not None and result_request is not None:
                        fresh_run = await db.get(m.AgentRun, run_id, populate_existing=True)
                        fresh_ctx = fresh_run.context if fresh_run is not None else None
                        result_missing = result_request.result_key not in (fresh_ctx or {})
                    finish_verdict = harness.may_finish(
                        open_todos,
                        procedures=_active_procedures(active_skills),
                        result_missing=result_missing,
                    )
                    if not finish_verdict.ok:
                        # D1: the model tried to finish while its own checklist
                        # still has open items. Append its (otherwise-dropped)
                        # turn plus the reminder and go around again instead of
                        # returning "done" -- bounded on its own cap, but each
                        # round still consumes one `steps` iteration.
                        messages.append(
                            NeutralMessage(role="assistant", content=result.text, tool_calls=[])
                        )
                        messages.append(
                            NeutralMessage(role="user", content=finish_verdict.reminder or "")
                        )
                        continue

                    # Reaching here with todos still open means the round cap was
                    # hit, not that everything got done -- say so in the output
                    # instead of silently looking like a clean finish.
                    output_text = result.text
                    if wrap_up_due and not output_text.strip():
                        # The last step wrote nothing -- after tools ran, or
                        # empty even when asked again: the person would read
                        # "no answer" (spec §11.1, empty-answer round).
                        if (stopped := await _stopped()) is not None:
                            return stopped
                        if model_silent:
                            # The model is not answering: a wrap-up call
                            # would only wait on it once more.
                            said, plain = fallback_terms(
                                run_row.context if run_row is not None else None
                            )
                            output_text = wrap_up_reply(
                                None, turn_text=said or task_text, run_id=run_id, plain=plain
                            )
                        else:
                            output_text = await _wrap_up_answer()
                    if finish_verdict.exhausted_note is not None:
                        output_text = f"{output_text}\n\n{finish_verdict.exhausted_note}"
                    # The activity log below is written before the executor's
                    # check sees this text, so it is vetted here too (idempotent).
                    raw_output = output_text
                    output_text = await vet_answer_links(
                        db, tenant_id=tenant_id, scope=links_scope, text=raw_output
                    )
                    # Cut first, vet after: cutting a vetted text could shorten an
                    # issued URL into a different, unissued one. The feed lists no sources.
                    activity_detail = await vet_answer_links(
                        db,
                        tenant_id=tenant_id,
                        scope=links_scope,
                        text=await without_sources(db, run_row, raw_output[:500]),
                    )

                    task.state = "done"
                    # A rehearsal teaches the router nothing.
                    if auto_cfg is not None and not rehearsal:
                        # Task-success label: escalated runs needed strong;
                        # clean finishes teach weak_ok for similar prompts.
                        ar = (
                            ((run_row.context or {}).get("auto_router") or {})
                            if run_row is not None
                            else {}
                        )
                        escalated = bool(ar.get("escalated")) or bool(cascade_flag.get("escalated"))
                        record_preference_label(
                            auto_cfg,
                            messages=messages,
                            needs_strong=escalated,
                            source=("task_success_escalated" if escalated else "task_success_weak"),
                            turn_text=route_turn_text,
                        )
                        remember_agent_route(
                            agent,
                            auto_cfg,
                            run=run_row,
                            concrete=model_config,
                            use_affinity=route_affinity,
                        )
                    await record_activity(
                        db,
                        tenant_id=tenant_id,
                        agent_id=agent.id,
                        status=(
                            "warning" if finish_verdict.exhausted_note is not None else "success"
                        ),
                        message=f"{agent.name} completed: {task_text[:80]}",
                        detail=activity_detail or None,
                        cache_hit=cached_result is not None,
                    )
                    await maybe_checkpoint(
                        db,
                        tenant_id=tenant_id,
                        agent_id=agent.id,
                        task_id=task.id,
                        anchor=anchor,
                        tool_trace_delta=checkpoint_trace_delta,
                        tokens_since_checkpoint=tokens_since_checkpoint,
                        force=True,
                        contains_restricted=contains_restricted,
                    )
                    await _claude_event(tenant_id, "Stop", _hook_ctx())
                    return RunResult(
                        task.id,
                        agent.id,
                        "done",
                        output_text,
                        tool_trace,
                        steps,
                        pending_runs,
                        rendered_components,
                        todos,
                        step_timings,
                        contains_restricted=contains_restricted,
                    )

                messages.append(
                    NeutralMessage(
                        role="assistant",
                        content=result.text,
                        tool_calls=result.tool_calls,
                        # Anthropic's signed thinking blocks, which the next
                        # call must repeat ahead of these tool calls.
                        replay_blocks=list(result.replay_blocks),
                    )
                )
                # A skill's value_threshold guardrail declares BOTH its threshold
                # and the argument key it measures (`metric`). That key is
                # use-case config owned by the skill, so merge it into the value
                # spec here rather than assuming any key in the core.
                skill_metric_keys = [
                    g.metric
                    for s in active_skills
                    for g in s.definition.guardrails
                    if g.type == "value_threshold" and g.then == "require_approval" and g.metric
                ]
                call_value_spec: dict[str, Any] | None = value_spec
                if skill_metric_keys:
                    merged = dict(value_spec or {})
                    merged["direct_fields"] = [
                        *(merged.get("direct_fields") or []),
                        *skill_metric_keys,
                    ]
                    call_value_spec = merged
                step_had_tool_error = False
                step_tool_wait_ms = 0
                # Images view_images showed this turn, appended as ONE user
                # message after the last tool result (no provider takes an
                # image in a tool result).
                # Shared with the leg's end: a call of this turn may pause the
                # run before they are appended, and they are carried then.
                unshown_viewed.clear()
                turn_viewed = unshown_viewed
                # Spec §3.5: a turn's LEADING run of ALLOW-decision, read-tier,
                # non-control, non-outward tool calls dispatches concurrently
                # (bounded) when this connection's caps say the model can
                # cope with that. Everything from the first call that breaks
                # the run onward (a write, a control tool, a non-ALLOW
                # decision, an outward-declared call) still goes through the
                # per-call loop below unchanged. Batch eligibility uses B0,
                # tier, and outward classification; the read-tier gate runs
                # later in the normal per-call ordering after hooks.
                precomputed_outputs: dict[str, tuple[str, dt.datetime, int, ToolError | None]] = {}
                call_justifications: dict[str, str] = {}
                if (
                    harness.caps.parallel_tool_calls
                    and server is not None
                    and not isinstance(server, RoutedToolset)
                ):
                    read_batch: list[ToolCall] = []
                    read_checks: list[DataCheck] = []
                    for _pre_tc in result.tool_calls:
                        if _pre_tc.name in CONTROL_TOOL_NAMES or edition.claims(_pre_tc.name):
                            break
                        if _pre_tc.name not in {t.name for t in tools}:
                            break  # refused at its turn below
                        if _pre_tc.id in file_refusals:
                            break
                        pre_tier = _call_tier(
                            ToolCall(
                                id=_pre_tc.id,
                                name=_pre_tc.name,
                                arguments=strip_justification(_pre_tc.arguments)[0],
                            ),
                            scopes=tool_scopes,
                            config=connection_config,
                        )
                        if connection_key is not None and guardrail_lookup.planned_reads(
                            guardrail_ctx,
                            connection=connection_key,
                            tool=_pre_tc.name,
                            tier=pre_tier,
                            right=required_right(_pre_tc.name, tool_scopes),
                            arguments=_pre_tc.arguments,
                            config=connection_config,
                        ):
                            # A call whose rules read a record is never
                            # prefetched: its lookup runs in the step loop.
                            break
                        # No lookup in a pre-pass: record fields are doubt.
                        pre_decision = _authorize(
                            agent,
                            _pre_tc,
                            frame=frame,
                            guardrails=guardrail_ctx,
                            tier=pre_tier,
                            input_schema=_input_schema(_pre_tc.name),
                            delegation_depth=task.delegation_depth,
                            connection_key=connection_key,
                            tool_scopes=tool_scopes,
                            skill_tool_names=skill_tool_names,
                            value_spec=call_value_spec,
                            guardrail_attribute_specs=guardrail_attribute_specs,
                            recipient_fields=recipient_fields,
                            skill_thresholds=tuple(
                                g.gt
                                for s in active_skills
                                for g in s.definition.guardrails
                                if g.type == "value_threshold" and g.then == "require_approval"
                            ),
                            edition_offer=edition,
                            # The pre-pass calls the tool server before the
                            # per-call PEP: a read the mode withholds (/ask)
                            # must break the batch, not be fetched and dropped.
                            chat_mode=chat_mode,
                            config=connection_config,
                        )
                        stripped, justification = strip_justification(_pre_tc.arguments)
                        _pre_tc.arguments = stripped
                        call_justifications[_pre_tc.id] = justification
                        # An approved call is never prefetched: its approval
                        # is claimed before it runs, in the step loop below.
                        if pre_decision.effect is not Effect.ALLOW:
                            break
                        if (
                            _simulate(_pre_tc, scopes=tool_scopes, config=connection_config)
                            is not None
                        ):
                            # A rehearsal prefetches only calls it runs for real.
                            break
                        if pre_tier != "read":
                            break
                        if (
                            outward_target(
                                _pre_tc.name,
                                _pre_tc.arguments,
                                focus_spec,
                                outward_tools,
                                skip_spec=(
                                    connection_config.get("outward_skip_spec")
                                    if isinstance(connection_config, dict)
                                    else None
                                ),
                            )
                            is not None
                        ):
                            break
                        if _limits(
                            connection_key,
                            _pre_tc.name,
                            tier=pre_tier,
                            right=required_right(_pre_tc.name, tool_scopes),
                            config=connection_config,
                            arguments=_pre_tc.arguments,
                        ):
                            # Counted at dispatch, one call at a time: a
                            # prefetched call would run before its count.
                            break
                        pre_check = await _data_check(
                            _pre_tc.name, _pre_tc.arguments, connection_key
                        )
                        if pre_check.refusal is not None or not pre_check.may_answer:
                            # Refused at its turn below, which checks again.
                            break
                        read_batch.append(_pre_tc)
                        read_checks.append(pre_check)
                    if len(read_batch) > 1:
                        # Noted before any of them is sent: a file one returns
                        # is kept at once, with what the run says it read.
                        for index, pre_check in enumerate(read_checks):
                            noted = await _apply_data_check(
                                Decision(Effect.ALLOW, ""), pre_check, connection_key
                            )
                            if noted.effect is not Effect.ALLOW:
                                del read_batch[index:]  # refused at its turn below
                                break
                    if len(read_batch) > 1:
                        _read_batch_semaphore = asyncio.Semaphore(5)

                        async def _dispatch_precomputed(
                            call: ToolCall,
                            _sem: asyncio.Semaphore = _read_batch_semaphore,
                        ) -> tuple[str, str, dt.datetime, int, ToolError | None]:
                            async with _sem:
                                started_at = dt.datetime.now(dt.UTC)
                                tool_error: ToolError | None = None
                                try:
                                    result_text = await server.call(call.name, call.arguments)
                                except Exception as exc:  # surface tool errors to the model
                                    tool_error = classify_exception(
                                        exc,
                                        duration_s=(
                                            dt.datetime.now(dt.UTC) - started_at
                                        ).total_seconds(),
                                    )
                                    result_text = f"ERROR: {exc}"
                                duration_ms = int(
                                    (dt.datetime.now(dt.UTC) - started_at).total_seconds() * 1000
                                )
                                return call.id, result_text, started_at, duration_ms, tool_error

                        for (
                            call_id,
                            result_text,
                            started_at,
                            duration_ms,
                            precomputed_error,
                        ) in await asyncio.gather(
                            *(_dispatch_precomputed(call) for call in read_batch)
                        ):
                            precomputed_outputs[call_id] = (
                                result_text,
                                started_at,
                                duration_ms,
                                precomputed_error,
                            )
                for tc in result.tool_calls:
                    call_key = connection_key
                    call_scopes = tool_scopes
                    call_guardrails = guardrail_attribute_specs
                    call_recipients = recipient_fields
                    per_value = value_spec
                    call_focus = focus_spec
                    call_outward = outward_tools
                    auth_tc = tc
                    found = server.route(tc.name) if isinstance(server, RoutedToolset) else None
                    if isinstance(server, RoutedToolset):
                        if found is not None:
                            bundle = server.auth_by_connection.get(found.connection)
                            if isinstance(bundle, _McpAuth):
                                call_key = bundle.connection_key
                                call_scopes = bundle.tool_scopes
                                call_guardrails = bundle.guardrail_attribute_specs
                                call_recipients = bundle.recipient_fields
                                per_value = bundle.value_spec
                                call_focus = bundle.focus_spec
                                call_outward = bundle.outward_tools
                            auth_tc = ToolCall(id=tc.id, name=found.tool, arguments=tc.arguments)
                    owner = _conn_named(call_key)
                    call_config = (
                        owner.config
                        if owner is not None and isinstance(owner.config, dict)
                        else connection_config
                    )
                    call_value_spec: dict[str, Any] | None = per_value
                    if skill_metric_keys:
                        merged = dict(per_value or {})
                        merged["direct_fields"] = [
                            *(merged.get("direct_fields") or []),
                            *skill_metric_keys,
                        ]
                        call_value_spec = merged
                    #: A tool this leg was not offered: made up, or of a system that is
                    #: blocked, or whose login is gone. It is not the first system's.
                    unoffered = (
                        found is None
                        and tc.name not in {t.name for t in tools}
                        and tc.name not in CONTROL_TOOL_NAMES
                        and tc.name not in skill_tool_names
                        and not edition.claims(tc.name)
                    )
                    #: Of the run's own system all the same, as far as is known: that one could
                    #: not be listed. What the person has to do about it is said then.
                    unlisted = (
                        unoffered
                        and call_key is not None
                        and call_key not in withheld_tools
                        and may_be_of(tc.name, call_key)
                    )
                    #: One by a name somebody decided about for a system the run had: since
                    #: renamed or removed.
                    nowhere = (
                        unoffered
                        and decided is not None
                        and decided.of_a_changed_system(
                            tc.name, {name: each.id for name, each in conns_by_key.items()}
                        )
                    )
                    # Where the call goes, as its card names it: a decision
                    # about the same call on another system is not about it.
                    target = _call_target(
                        server,
                        None if unoffered else owner,
                        auth_tc.name,
                        core=is_core_call(auth_tc.name, routed=auth_tc.name != tc.name),
                    )
                    # Reloaded for EVERY call: a grant revoked or a seat lost
                    # since the last call bites now (§4, Review Focus 4).
                    # The call a decider approved with words of their own: it
                    # alone still runs as the run's person asked for it (R62).
                    as_named = target.call(
                        _call_sig(
                            ToolCall(
                                id=tc.id,
                                name=tc.name,
                                arguments=strip_justification(tc.arguments)[0],
                            )
                        )
                    )
                    asked = runs_as_asked(decided, as_named)
                    carried = _carried(call_key, as_named)
                    direct_view = await _direct_view(asked, carried)
                    # A skill load is no connection's call either: `authorize`
                    # decides it as a read (an early ALLOW, as here: unrouted,
                    # not an edition call). Its `call_key` is only the run's
                    # fallback connection, which it never reaches.
                    skill_load = (
                        tc.name in skill_tool_names
                        and auth_tc.name == tc.name
                        and not edition.claims(tc.name)
                    )
                    direct_call = (
                        direct_run is not None
                        and not unoffered
                        and direct_view.reaches(call_key)
                        and not is_core_call(auth_tc.name, routed=auth_tc.name != tc.name)
                        and not skill_load
                    )
                    direct_nudge = False
                    # Tiered as the B gate tiers it (on the arguments as they
                    # will be sent), so the rules judge the tier a held call's
                    # card stores.
                    call_tier = _call_tier(
                        ToolCall(
                            id=auth_tc.id,
                            name=auth_tc.name,
                            arguments=strip_justification(auth_tc.arguments)[0],
                        ),
                        scopes=call_scopes,
                        config=call_config,
                        advertised=tc.name,
                    )
                    # A connection's own call reads the record its rules
                    # compare first, on the arguments decided below.
                    connection_call = (
                        not is_core_call(auth_tc.name, routed=auth_tc.name != tc.name)
                        and not skill_load
                        and not (auth_tc.name == tc.name and edition.claims(tc.name))
                        and tc.id not in file_refusals
                    )
                    # May the call's data reach whoever asked: checked before
                    # anything is read for it, applied to the decision below.
                    data_check = (
                        await _data_check(auth_tc.name, auth_tc.arguments, call_key, asked, carried)
                        if connection_call and (not unoffered or unlisted)
                        else DataCheck()
                    )
                    call_records = (
                        await _record_values(
                            auth_tc.name,
                            auth_tc.arguments,
                            call_key=call_key,
                            tier=call_tier,
                            scopes=call_scopes,
                            config=call_config,
                            value_spec=call_value_spec,
                            attribute_specs=call_guardrails,
                            data_check=data_check,
                        )
                        if connection_call and not unoffered
                        else NO_RECORD_VALUES
                    )
                    decision = _authorize(
                        agent,
                        auth_tc,
                        frame=frame,
                        guardrails=guardrail_ctx,
                        tier=call_tier,
                        input_schema=_input_schema(tc.name),
                        delegation_depth=task.delegation_depth,
                        connection_key=call_key,
                        tool_scopes=call_scopes,
                        skill_tool_names=skill_tool_names,
                        value_spec=call_value_spec,
                        guardrail_attribute_specs=call_guardrails,
                        recipient_fields=call_recipients,
                        narrowing=pinned["narrowing"] or {},
                        is_team_lead=bool(pinned["is_team_lead"]),
                        skill_thresholds=tuple(
                            g.gt
                            for s in active_skills
                            for g in s.definition.guardrails
                            if g.type == "value_threshold" and g.then == "require_approval"
                        ),
                        chat_mode=chat_mode,
                        edition_offer=edition,
                        direct_access=direct_view,
                        # Renamed by the route: the model named a connection's
                        # tool (`<connection>.ask_user`). execute_control_tool below
                        # sees the advertised name and leaves it to the
                        # connection, so a core tool's allowance must not
                        # decide it. A bare name is dispatched as the core tool
                        # when it is one, so it is decided as one.
                        routed=auth_tc.name != tc.name,
                        record_values=call_records,
                        config=call_config,
                    )
                    if (
                        tc.name == auth_tc.name == MEMORY_WRITE.name
                        and decision.effect is not Effect.DENY
                        and temporary_chat
                    ):
                        # A temporary chat keeps no notes -- refused here, before
                        # a company write could park the run for an approval.
                        decision = Decision(Effect.DENY, NO_MEMORY_REFUSAL)
                    if (
                        tc.name == auth_tc.name == MEMORY_WRITE.name
                        and decision.effect is not Effect.DENY
                        and await keeps_nothing_of(db, agent, run_id)
                    ):
                        # Likewise: the card would show the words.
                        decision = Decision(Effect.DENY, NOT_OF_ONES_OWN)
                    if tc.id in file_refusals:
                        decision = Decision(Effect.DENY, file_refusals[tc.id])
                    if direct_call and decision.effect is not Effect.DENY:
                        decision = await _direct_right_check(
                            decision,
                            view=direct_view,
                            call_key=call_key,
                            owner=_conn_named(call_key),
                            right=required_right(auth_tc.name, call_scopes),
                        )
                    # The Copilot's read_resource is a core tool, so it is not a
                    # `direct_call` above; it still reads through the
                    # connection this run opened for its grant, and needs the
                    # same per-call right check (R17).
                    direct_read_conn: m.McpConnection | None = None
                    if (
                        agent.is_tenant_assistant
                        and direct_run is not None
                        and auth_tc.name == READ_RESOURCE.name
                        and tc.name == auth_tc.name
                    ):
                        read_key = str(tc.arguments.get("connection", "")).strip() or None
                        if direct_view.reaches(read_key):
                            direct_read_conn = _conn_named(read_key)
                            if decision.effect is not Effect.DENY:
                                decision = await _direct_right_check(
                                    decision,
                                    view=direct_view,
                                    call_key=read_key,
                                    owner=direct_read_conn,
                                    right="read",
                                )
                    decision = await _apply_data_check(decision, data_check, call_key)
                    if tc.id in call_justifications:
                        justification = call_justifications[tc.id]
                    else:
                        stripped, justification = strip_justification(tc.arguments)
                        tc.arguments = stripped
                    this_call = target.call(_call_sig(tc))
                    # Resume of a previously-suspended run: an operator already
                    # decided this exact call. Honour that instead of suspending
                    # again -- approve executes it, reject turns it into a DENY
                    # the model sees and moves past.
                    if decision.effect is Effect.REQUIRE_APPROVAL and decided:
                        decided_verdict = decided.get(this_call)
                        if decided_verdict == "approve" and await _reserve(tc.id, this_call):
                            # Set aside; claimed just before it runs: one
                            # approval, one call.
                            decision = guardrail_runtime.approved(decision)
                        elif decided_verdict == "reject":
                            decision = Decision(
                                Effect.DENY, rejection_text(decided.entry(this_call))
                            )
                    decision = told_why(decision, decided, this_call)
                    decision = await told_of_changed_system(
                        db, run=run_row, decisions=decided, call=this_call, decision=decision
                    )
                    if connection_call or direct_read_conn is not None:
                        reads_on = (
                            direct_read_conn.name
                            if direct_read_conn is not None
                            else None
                            if unoffered
                            else call_key
                        )
                        decision = await _own_login_left(
                            decision, view=direct_view, call_key=reads_on, call=this_call
                        )
                    if unoffered and decision.effect is not Effect.DENY:
                        # Held, its card would name a system it does not go to, and the
                        # yes to it could never be carried out.
                        refused = f"unknown tool {tc.name!r}"
                        if unlisted:
                            try:
                                await _require_login(data_check, auth_tc.name, call_key)
                            except (ConnectionRequired, PermissionError) as why:
                                refused = str(why)
                        decision = Decision(Effect.DENY, refused)
                    # Reaching for a connection whose account is missing asks
                    # the person for it now (quiet until then, E2E N3).
                    await _ask_when_reached(db, run_row, startup_unavailable, tc)
                    # A reading core tool runs under the frame's routine verdict
                    # on a connection it does not belong to (none at all on a
                    # Copilot chat): what applies to it is an ALLOW, so that is
                    # what the audit records, marked, with its result (spec
                    # §5.7). `decision` itself stays as the PEP gave it. Only
                    # the core tool itself: a routed call keeps its real name
                    # in `auth_tc` and goes to the connection.
                    audited, audit_terms = audited_decision(
                        decision,
                        tc.name,
                        core_call=is_core_call(auth_tc.name, routed=auth_tc.name != tc.name),
                    )
                    ran_despite_denial = bool(audit_terms)
                    #: Refused, here or for want of a server below, and no tool of the run.
                    nobodys = (
                        (
                            decision.effect is Effect.DENY
                            or (decision.effect is Effect.ALLOW and server is None)
                        )
                        and found is None
                        and not nowhere
                        and tc.name not in CONTROL_TOOL_NAMES
                        and tc.name not in skill_tool_names
                        and is_nobodys(
                            tc.name,
                            offered={t.name for t in tools},
                            withheld=withheld_tools,
                            connections=conns_by_key,
                        )
                    )
                    record_tool_call(tool=tc.name, decision=audited.effect.value)
                    with get_tracer().start_as_current_span("tool.call") as tool_span:
                        tool_span.set_attribute("tool", tc.name)
                        tool_span.set_attribute("decision", audited.effect.value)
                        await append_event(
                            db,
                            tenant_id=tenant_id,
                            actor_type="agent",
                            actor_id=agent.id,
                            category="tool_action",
                            action=f"tool.call:{tc.name}",
                            # An edition call keeps its arguments out of the audit; its own
                            # `edition_tool.called` event is the record of it.
                            resource=(
                                {"tool": tc.name, **audit_link, **audit_terms}
                                if edition.claims(tc.name)
                                else {
                                    "tool": tc.name,
                                    "arguments": told_arguments(
                                        tc.name,
                                        tc.arguments,
                                        core=is_core_call(
                                            auth_tc.name, routed=auth_tc.name != tc.name
                                        ),
                                        nobodys=nobodys,
                                    ),
                                    **audit_link,
                                    **audit_terms,
                                }
                            ),
                            decision=audited.effect.value,
                            reason=audited.reason or None,
                            originating_operator=originating_operator,
                        )
                        pre_hook = await _claude_event(
                            tenant_id,
                            "PreToolUse",
                            tool_event(
                                tool_name=tc.name,
                                tool_input=_for_hooks(tc, auth_tc),
                                **_hook_ctx(),
                            ),
                            tool_name=tc.name,
                        )
                        if pre_hook.blocked:
                            output = f"ERROR: {pre_hook.reason or 'blocked by plugin hook'}"
                            if edition.claims(tc.name):
                                # Never dispatched, but still a call: audited
                                # like every other refused edition call.
                                await audit_edition_call(
                                    db,
                                    tenant_id=tenant_id,
                                    agent=agent,
                                    tool=tc.name,
                                    run_id=run_id,
                                    refusal=pre_hook.reason or "blocked by plugin hook",
                                    originating_operator=originating_operator,
                                )
                            tool_trace.append(
                                {
                                    "tool": tc.name,
                                    "id": tc.id,
                                    "arguments": kept_arguments(
                                        tc.name,
                                        tc.arguments,
                                        core=is_core_call(
                                            auth_tc.name, routed=auth_tc.name != tc.name
                                        ),
                                    ),
                                    "result": output[:300],
                                    "step": steps,
                                    "connection": call_key,
                                    # A plugin hook refusing the call is a
                                    # denial, not a failure: nothing was
                                    # attempted, so the timeline must not
                                    # render it as the tool breaking.
                                    "state": "denied",
                                }
                            )
                            await _live_tool_call(tool_trace[-1])
                            messages.append(
                                NeutralMessage(
                                    role="tool",
                                    content=output,
                                    tool_call_id=tc.id,
                                    name=tc.name,
                                )
                            )
                            harness.state.repeat, repeat_reminder = track_repeat_tool_call(
                                harness.state.repeat, tc
                            )
                            if repeat_reminder is not None:
                                messages.append(
                                    NeutralMessage(role="user", content=repeat_reminder)
                                )
                            checkpoint_trace_delta.append(tool_trace[-1])
                            if auto_cfg is not None:
                                bumped = await escalate_auto_router(
                                    db,
                                    auto_cfg,
                                    tenant_id=tenant_id,
                                    agent_id=agent.id,
                                    run=run_row,
                                    agent=agent,
                                    reason="tool_error",
                                    messages=messages,
                                    tools=_offered(),
                                    turn_text=route_turn_text,
                                    attached_chars=route_attached_chars,
                                    use_affinity=route_affinity,
                                    needs_vision=_needs_vision(),
                                    contains_restricted=contains_restricted,
                                )
                                if bumped is not None:
                                    model_config, _decision = bumped
                                    provider = model_config.provider
                                    model = model_config.model
                                    model_locality = model_config.locality
                            await _claude_event(
                                tenant_id,
                                "PostToolUseFailure",
                                tool_result(
                                    tool_name=tc.name,
                                    tool_input=_for_hooks(tc, auth_tc),
                                    result=output,
                                    **_hook_ctx(),
                                ),
                                tool_name=tc.name,
                            )
                            reserved.pop(
                                tc.id, None
                            )  # never dispatched: the approval is free again
                            continue
                        gate_verdict = None
                        #: The gate run on a call the rules held (see below).
                        hold_probe: GateVerdict | None = None
                        # A reading core tool that runs under the routine frame
                        # denial still reaches the web: it asks per host too.
                        if decision.effect is Effect.ALLOW or (
                            ran_despite_denial and auth_tc.name in WEB_TOOLS
                        ):
                            if auth_tc.name in WEB_TOOLS:
                                # As it stands now: words from a messenger may have
                                # come in while the model wrote this call.
                                web_consent = await web_consent_now(db, run_row, harness.state)
                            gate_verdict = _gate(
                                auth_tc,
                                scopes=call_scopes,
                                config=call_config,
                                connection=call_key,
                                spec=call_focus,
                                advertised=tc.name,
                                direct=direct_call,
                                rules_decided=guardrail_runtime.rules_decided(decision),
                            )
                            if gate_verdict.effect == "ask":
                                decided_verdict = decided.get(this_call) if decided else None
                                if _approved(tc.id, this_call) or (
                                    decided_verdict == "approve"
                                    and await _reserve(tc.id, this_call)
                                ):
                                    decision = guardrail_runtime.approved(decision)
                                elif decided_verdict == "reject":
                                    decision = Decision(
                                        Effect.DENY,
                                        rejection_text(decided.entry(this_call) if decided else {}),
                                    )
                                else:
                                    decision = Decision(
                                        Effect.REQUIRE_APPROVAL, gate_verdict.preview
                                    )
                            elif (
                                gate_verdict.effect == "deny"
                                and gate_verdict.rule == "read_before_write"
                                and decided
                                and (
                                    _approved(tc.id, this_call)
                                    or decided.get(this_call) == "approve"
                                )
                                and _open_proof(call_key, this_call, tc.id)
                                and await _reserve(tc.id, this_call)
                            ):
                                # A resumed leg starts with a fresh ledger, but
                                # a held write passed this very gate (the read
                                # happened) before it was parked, and a person
                                # then approved exactly this call.
                                decision = guardrail_runtime.approved(decision)
                            elif gate_verdict.effect == "deny":
                                decision = Decision(Effect.DENY, gate_verdict.reason)
                            tool_span.set_attribute("decision", decision.effect.value)
                        elif (
                            decision.effect is Effect.REQUIRE_APPROVAL
                            and guardrail_runtime.rules_decided(decision)
                        ):
                            # Held by the agent's rules: the gate's own
                            # refusals (a procedure, read-before-write, a web
                            # refusal) still come first -- a person must not
                            # be asked to approve a call that would only be
                            # refused. Its posture is the rules' already.
                            hold_probe = _gate(
                                auth_tc,
                                scopes=call_scopes,
                                config=call_config,
                                connection=call_key,
                                spec=call_focus,
                                advertised=tc.name,
                                direct=direct_call,
                                rules_decided=True,
                            )
                            if hold_probe.effect == "deny":
                                decision = Decision(Effect.DENY, hold_probe.reason)
                                tool_span.set_attribute("decision", decision.effect.value)
                        on_the_yes = direct_call and call_key in direct_view.ended
                        if (
                            (asked or on_the_yes)
                            and decision.effect is Effect.ALLOW
                            and not await _reserve(tc.id, this_call)
                        ):
                            # Held or not by now, it runs as asked on that
                            # approval alone, so it uses it up.
                            decision = Decision(Effect.DENY, _APPROVAL_USED)
                        elif on_the_yes and decision.effect is Effect.REQUIRE_APPROVAL:
                            # The access has ended: nobody is asked anew.
                            decision = Decision(Effect.DENY, _APPROVAL_USED)
                        elif decision.effect is Effect.ALLOW:
                            # Nor when the rules let it through since: a yes to this very
                            # call is one more time, and used up by it.
                            await _reserve(tc.id, this_call)
                        if decision.effect is Effect.REQUIRE_APPROVAL and (
                            full := await usage_full(
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool_key=call_key,
                                limits=(
                                    _granted_limits(
                                        direct_view,
                                        call_key,
                                        auth_tc.name,
                                        config=call_config,
                                        arguments=auth_tc.arguments,
                                    )
                                    if direct_call
                                    else _limits(
                                        call_key,
                                        auth_tc.name,
                                        tier=call_tier,
                                        right=required_right(auth_tc.name, call_scopes),
                                        config=call_config,
                                        arguments=auth_tc.arguments,
                                    )
                                ),
                            )
                        ):
                            # Never ask a person to approve a call the usage
                            # limit would refuse once approved.
                            decision = Decision(Effect.DENY, usage_limit_reason(full))
                        if (
                            decision.effect is Effect.REQUIRE_APPROVAL
                            and connection_call
                            and stands_for(call_config, auth_tc.name) is not None
                            and (
                                too_far := await check_blast_radius(
                                    db,
                                    tenant_id=tenant_id,
                                    run_id=run_id,
                                    frame=frame,
                                    identities=changed_records(
                                        auth_tc.name,
                                        auth_tc.arguments,
                                        call_focus,
                                        call_config,
                                        run_id=run_id,
                                    ),
                                )
                            )
                            is not None
                        ):
                            # Nor one that reaches more records than a run
                            # may change.
                            decision = Decision(Effect.DENY, too_far.removeprefix("ERROR: "))
                        # A rehearsal decides here, after the policy (a denial
                        # stays a denial) and before an approval is raised or
                        # anything is dispatched.
                        simulated: Simulated | None = (
                            _simulate(
                                auth_tc,
                                scopes=call_scopes,
                                config=call_config,
                                advertised=tc.name,
                                needs_approval=decision.effect is Effect.REQUIRE_APPROVAL,
                            )
                            if decision.effect is not Effect.DENY or ran_despite_denial
                            else None
                        )
                        if simulated is not None:
                            decision = Decision(Effect.ALLOW, "simulated in a rehearsal")
                        if decision.effect is Effect.REQUIRE_APPROVAL and (
                            waits := await _already_waits(
                                auth_tc.name,
                                tc.arguments,
                                None
                                if is_core_call(auth_tc.name, routed=auth_tc.name != tc.name)
                                else owner,
                                _session_login(
                                    direct_read_conn.name
                                    if direct_read_conn is not None
                                    else call_key
                                ),
                            )
                        ):
                            decision = Decision(Effect.DENY, waits)
                        if decision.effect is Effect.REQUIRE_APPROVAL:
                            task.state = "waiting_for_approval"
                            # Not over a pause or stop somebody made during the run: the
                            # executor no longer holds the agent row (oc8.runtime.agent_status).
                            await settle_agent_status(db, agent, "waiting_for_approval")
                            hold_terms: tuple[str, dict[str, Any], dict[str, Any]] | None = None
                            if tc.name == "memory_write":
                                record = await write_memory(
                                    db,
                                    tenant_id=tenant_id,
                                    agent=agent,
                                    tier=str(tc.arguments.get("tier", "")),
                                    content=str(tc.arguments.get("content", "")),
                                    metadata={"task_id": str(task.id)},
                                    source_run_id=run_id,
                                    model_locality=model_locality,
                                    member_id=(
                                        await member_behind_run_task(
                                            db, tenant_id=tenant_id, task=task, run_id=run_id
                                        )
                                        if agent.is_tenant_assistant
                                        else None
                                    ),
                                )
                                ar = await raise_approval(
                                    db,
                                    tenant_id=tenant_id,
                                    agent_id=agent.id,
                                    task_id=task.id,
                                    action_type="memory_write",
                                    title=f"{agent.name} wants to write company memory",
                                    detail=decision.reason,
                                    payload={
                                        "memory_record_id": str(record.id),
                                        "tier": str(tc.arguments.get("tier", "")),
                                        "content": str(tc.arguments.get("content", "")),
                                        "justification": justification,
                                        "preview": (
                                            gate_verdict.preview if gate_verdict is not None else ""
                                        ),
                                        **(await class_of_run(db, run_id)),
                                    },
                                    reason_code=decision.reason_code,
                                    reason_context=decision.context,
                                )
                            else:
                                # Same declaration-driven helpers the gateway and the
                                # isolated runtime use, so a held write carries the
                                # same links whichever runtime raised it.
                                link_ctx = await _link_ctx(call_key)
                                held_record = the_record(
                                    record_identities(
                                        auth_tc.name, tc.arguments, call_focus, call_config
                                    )
                                )
                                link = (
                                    link_for(
                                        link_ctx,
                                        entity=held_record[0],
                                        ref=held_record[1],
                                        args=tc.arguments,
                                    )
                                    if held_record is not None
                                    else None
                                )
                                hold_terms = (
                                    await _direct_hold_terms(
                                        call_key if direct_read_conn is None else read_key,
                                        decision,
                                        tc.name,
                                    )
                                    if direct_call or direct_read_conn is not None
                                    else None
                                )
                                if (
                                    hold_terms is None
                                    and gate_verdict is not None
                                    and gate_verdict.scope is not None
                                    and (own_turn := await _direct.own_chat_turn(db, run_row))
                                    is not None
                                ):
                                    # A web host (or search) asked on the
                                    # member's own chat turn: their card.
                                    hold_terms = await _direct.web_hold(
                                        db,
                                        direct=own_turn,
                                        agent=agent,
                                        scope=gate_verdict.scope,
                                    )
                                # Did read-before-write pass for this call as it
                                # stands? The B gate answered "ask" (it ran, so it
                                # passed), or the PEP held the call before the gate
                                # ever ran: probe the gate on the current ledger.
                                if gate_verdict is not None:
                                    read_ok_at_hold = gate_verdict.effect == "ask"
                                elif is_core_call(auth_tc.name, routed=auth_tc.name != tc.name):
                                    read_ok_at_hold = False
                                else:
                                    probe = hold_probe or _gate(
                                        auth_tc,
                                        scopes=call_scopes,
                                        config=call_config,
                                        connection=call_key,
                                        spec=call_focus,
                                        advertised=tc.name,
                                        direct=direct_call,
                                    )
                                    read_ok_at_hold = probe.effect != "deny"
                                # Why the call is held, for "Immer erlauben"
                                # (`guardrails.card_rule`): only a plain hold
                                # offers it.
                                held_by = card_guardrail(
                                    decision.context,
                                    connection=call_key,
                                    tool=auth_tc.name,
                                    gate=gate_verdict,
                                )
                                ar = await raise_approval(
                                    db,
                                    tenant_id=tenant_id,
                                    agent_id=agent.id,
                                    task_id=task.id,
                                    action_type="tool_send",
                                    title=(
                                        hold_terms[0]
                                        if hold_terms is not None
                                        else f"{agent.name} wants to call {tc.name}"
                                    ),
                                    detail=decision.reason,
                                    payload={
                                        "tool": tc.name,
                                        "arguments": tc.arguments,
                                        "justification": justification,
                                        # Every turn of a chat shares one task:
                                        # only the run id says which turn's run
                                        # the decision resumes.
                                        **({"run_id": str(run_id)} if run_id is not None else {}),
                                        # Held by the rules before the gate
                                        # ran: the same question it would ask.
                                        "preview": (
                                            gate_verdict.preview
                                            if gate_verdict is not None
                                            else harness.preview(
                                                auth_tc,
                                                connection=call_key or "oc8",
                                                config=call_config,
                                                record_label=describe_call(
                                                    auth_tc.name,
                                                    auth_tc.arguments,
                                                    call_focus,
                                                    call_config,
                                                )
                                                or "",
                                            )
                                            if guardrail_runtime.rules_decided(decision)
                                            else ""
                                        ),
                                        # Raised after the B gate answered "ask":
                                        # read-before-write had passed for it.
                                        **(
                                            {
                                                "read_before_write_ok": True,
                                                "gate_connection": call_key or "oc8",
                                            }
                                            if read_ok_at_hold
                                            else {}
                                        ),
                                        # What "always allow" reads
                                        # (approvals.allow_rules): the call's
                                        # tier and the connection, by id --
                                        # None for a core tool, and no key
                                        # at all for a connection tool whose
                                        # connection is unresolved (never a
                                        # rule: it would share a core tool's
                                        # key).
                                        "risk_tier": (
                                            gate_verdict.tier
                                            if gate_verdict is not None
                                            and gate_verdict.scope is not None
                                            else card_tier(
                                                _call_tier(
                                                    auth_tc,
                                                    scopes=call_scopes,
                                                    config=call_config,
                                                    advertised=tc.name,
                                                ),
                                                auth_tc.name,
                                                auth_tc.arguments,
                                                scopes=call_scopes,
                                                config=call_config,
                                            )
                                        ),
                                        # A web-access ask: the host (or
                                        # `web_search`) it is about.
                                        **(
                                            {"scope": gate_verdict.scope}
                                            if gate_verdict is not None
                                            and gate_verdict.scope is not None
                                            else {}
                                        ),
                                        **_card_connection(
                                            owner,
                                            core=is_core_call(
                                                auth_tc.name, routed=auth_tc.name != tc.name
                                            ),
                                        ),
                                        **({"guardrail": held_by} if held_by else {}),
                                        **({"record_url": link} if link else {}),
                                        **(hold_terms[1] if hold_terms is not None else {}),
                                        **(await _held_file_terms(tc.name, tc.arguments)),
                                    },
                                    reason_code=decision.reason_code,
                                    reason_context=decision.context,
                                    record_url=link,
                                    related_links=related_links(link_ctx, tc.arguments),
                                    **(
                                        hold_terms[2]
                                        if hold_terms is not None
                                        else {"department_id": DERIVE}
                                    ),
                                )

                            await publish_created(db, ar)
                            tool_trace.append(
                                {
                                    "tool": tc.name,
                                    "id": tc.id,
                                    "arguments": tc.arguments,
                                    # `decision` stays: approval_resume.py's
                                    # sibling list uses the same word, and
                                    # removing a key nothing forced us to
                                    # remove is how an old run's record stops
                                    # rendering. `state` is the field the
                                    # timeline reads.
                                    "decision": "require_approval",
                                    "step": steps,
                                    "connection": call_key,
                                    "state": "awaiting_approval",
                                    "reason": decision.reason,
                                }
                            )
                            if direct_call and direct_run is not None:
                                # Run log: whom the Copilot acted for (§8).
                                tool_trace[-1]["actingMember"] = str(direct_run.member_id)
                            await _live_tool_call(tool_trace[-1])
                            checkpoint_trace_delta.append(tool_trace[-1])
                            await maybe_checkpoint(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                task_id=task.id,
                                anchor=anchor,
                                tool_trace_delta=checkpoint_trace_delta,
                                tokens_since_checkpoint=tokens_since_checkpoint,
                                force=True,
                                contains_restricted=contains_restricted,
                            )
                            await _finish_step_timing(step_rec, step_tool_wait_ms)
                            return RunResult(
                                task.id,
                                agent.id,
                                "waiting_for_approval",
                                decision.reason,
                                tool_trace,
                                steps,
                                pending_runs,
                                rendered_components,
                                todos,
                                step_timings,
                                contains_restricted=contains_restricted,
                            )

                        # Ledger outward attribution must follow the tool that
                        # actually ran. B4 may replace tc; keep the gated name.
                        gated_tool_name = tc.name
                        if (
                            decision.effect is Effect.ALLOW
                            and simulated is None
                            and gate_verdict is not None
                            and should_clarify(
                                gate_verdict.tier,
                                allowed_unasked=gate_verdict.effect == "allow"
                                and not guardrail_runtime.approved_by_person(decision),
                                clarify_enabled=definition.get("clarify_before_irreversible")
                                is not False,
                                already_done=harness.state.clarification_done,
                            )
                        ):
                            clarify_tier = gate_verdict.tier
                            clarify_tool = tc.name
                            run_context = next(
                                (
                                    msg.content
                                    for msg in messages
                                    if msg.role == "user"
                                    and isinstance(msg.content, str)
                                    and msg.content.startswith("# Run context")
                                ),
                                "",
                            )
                            call_json = json.dumps(
                                {
                                    "name": tc.name,
                                    "arguments": strip_justification(tc.arguments)[0],
                                },
                                sort_keys=True,
                            )
                            clarify_msgs = clarification_prompt(
                                task_text=task_text,
                                run_context=run_context,
                                ledger_block=render_ledger_block(harness.state.ledger),
                                call_json=call_json,
                            )
                            reply_text = "NONE"
                            try:
                                clarify_req_id = uuid.uuid4()
                                clarify_result = await _complete(
                                    replace(resolved_params, temperature=0.0),
                                    clarify_req_id,
                                    clarify_msgs,
                                    tls=[],
                                    publish=False,
                                )
                                await _record(clarify_result, clarify_req_id)
                                reply_text = clarify_result.text or ""
                            except Exception:
                                logger.warning(
                                    "clarification checkpoint failed for tool=%s",
                                    clarify_tool,
                                    exc_info=True,
                                )
                            chat = run_row is not None and run_row.source == "chat"
                            tc = apply_clarification(tc, reply_text, chat=chat, state=harness.state)
                            this_call = target.call(_call_sig(tc))
                            facts = parse_clarification(reply_text)
                            logger.info(
                                "clarification checkpoint tool=%s tier=%s %s",
                                clarify_tool,
                                clarify_tier,
                                facts if facts is not None else "NONE",
                            )

                        _precomputed_duration_ms: int | None = None
                        if tc.id in precomputed_outputs:
                            _, _tool_call_started_at, _, _ = precomputed_outputs[tc.id]
                        else:
                            _tool_call_started_at = dt.datetime.now(dt.UTC)
                        tool_error: ToolError | None = None
                        overview: str | None = None
                        cite: str | None = None
                        #: A frame denial's PDP reason, for the call record
                        #: (tool_error carries the model's sentence instead).
                        denial_record_reason: str | None = None
                        source = mcp_conn.name if mcp_conn is not None else "oc8"
                        # Whether this call is actually dispatched anywhere -- a
                        # control tool, or the tool server. The two branches
                        # below that refuse it before dispatch set this False so
                        # the append site omits the timing keys entirely, the
                        # same as the `pre_hook.blocked` short-circuit above:
                        # `avgToolCallDurationMs` averages calls that RAN, and a
                        # near-zero duration for one that never left the process
                        # would silently drag every denial into that average.
                        _tool_call_dispatched = True
                        #: The claims this very call made, given back if it
                        #: creates nothing.
                        claimed: list[tuple[str, str]] = []
                        created_nothing = False
                        writes = required_right(auth_tc.name, call_scopes) != "read"
                        # Without a login nothing was judged: the call goes on
                        # to fail for want of one, never to an earlier call's
                        # answer.
                        may_answer = data_check.may_answer
                        offered_tool = next(
                            (tool for tool in _offered() if tool.name == tc.name), None
                        )
                        idempotent = (
                            offered_tool is not None
                            and offered_tool.annotations is not None
                            and offered_tool.annotations.get("idempotentHint") is True
                        )
                        access_identities = record_identities(
                            auth_tc.name, tc.arguments, call_focus, call_config
                        )
                        identities = (
                            changed_records(
                                auth_tc.name,
                                tc.arguments,
                                call_focus,
                                call_config,
                                run_id=run_id,
                            )
                            if writes and may_answer
                            else ()
                        )
                        record_label = describe_call(
                            auth_tc.name, tc.arguments, call_focus, call_config
                        ) or (" ".join(access_identities[0]) if len(access_identities) == 1 else "")
                        # view_images reads the run's files here, the
                        # engine's stand-in for what the isolated shell does
                        # with /workspace; the dispatch checks them again. A
                        # call that is not allowed (a mode's refusal) reads
                        # nothing: the dispatch answers it with the denial.
                        view_local: dict[str, Any] | None = None
                        view_refusal: str | None = None
                        if (
                            simulated is None
                            and tc.name == view_images.VIEW_IMAGES
                            and auth_tc.name == tc.name
                            and decision.effect is Effect.ALLOW
                        ):
                            run_files = current_run_files()
                            if not any(t.name == tc.name for t in _offered()):
                                view_refusal = (
                                    "view_images is not available here: it needs a model "
                                    "that can see images."
                                )
                            elif run_files is None:
                                view_refusal = "view_images needs a run with files."
                            else:
                                read = await view_images.read_run_images(
                                    db, run_files, tc.arguments
                                )
                                if isinstance(read, str):
                                    view_refusal = read
                                else:
                                    view_local = read
                        # One approval, one call -- for a tool oc8 carries out
                        # itself as for a connection's, which is claimed at its
                        # own dispatch below, after what may still refuse it.
                        on_approval = (
                            simulated is None
                            and view_refusal is None
                            and decision.effect is Effect.ALLOW
                            and (
                                tc.name in CONTROL_TOOL_NAMES
                                or tc.name in skill_tool_names
                                or edition.claims(tc.name)
                            )
                            and reserved.get(tc.id) == this_call
                        )
                        approval_lost = on_approval and not await _claim_at_dispatch(
                            tc.id, this_call
                        )
                        control = (
                            None
                            if simulated is not None or approval_lost
                            else ControlOutcome(output=f"ERROR: {view_refusal}")
                            if view_refusal is not None
                            else await execute_control_tool(
                                db,
                                tenant_id=tenant_id,
                                agent=agent,
                                task=task,
                                tc=tc,
                                decision=decision,
                                assigned_skills=assigned_skills,
                                active_skills=active_skills,
                                mcp_conn=mcp_conn,
                                originating_operator=originating_operator,
                                run_id=run_id,
                                pinned=pinned,
                                harness_state=harness.state,
                                active_procedure_skills=[
                                    s for s in active_skills if s.definition.steps
                                ],
                                edition_offer=edition,
                                direct_read_conn=direct_read_conn,
                                local_result=view_local,
                            )
                        )
                        if (
                            control is not None
                            and on_approval
                            and control.output.startswith("ERROR:")
                        ):
                            cause = control.output.removeprefix("ERROR:").strip()
                            control.output = f"ERROR: {_APPROVAL_SPENT}{cause}"
                        if control is not None:
                            if tc.name == ENTER_AGENT_MODE.name and not control.output.startswith(
                                "ERROR"
                            ):
                                # Ruling A6: the rest of this leg runs in Agent
                                # mode -- every later call is decided by it and
                                # `_offered()` recomputes the list for the next
                                # completion. The run's context already says so
                                # for the next leg (and for the isolated runtimes,
                                # which read it per call).
                                chat_mode = AGENT
                            # A core-owned tool (memory/ask/delegate/skill). The
                            # dispatcher is shared with the isolated runtime and
                            # deliberately mutates nothing here -- it reports, we
                            # store, because the two runtimes keep this state in
                            # different places. See oc8.agent.control_tools.
                            output = control.output
                            source = "oc8"
                            if rehearsal and control.suspend is not None:
                                # Nobody answers during a test run.
                                simulated = human_wait(
                                    "user" if control.suspend == "waiting_for_input" else "approval"
                                )
                                output = simulated.output
                                control.suspend = None
                            if control.images:
                                # Shown after every tool result of the turn.
                                turn_viewed.extend(control.images)
                            if control.output.startswith("ERROR:"):
                                tool_error = ToolError(
                                    kind="control",
                                    message=control.output.removeprefix("ERROR: ").strip(),
                                )
                            if control.contains_restricted:
                                await _mark_restricted()
                            if control.pending_run is not None:
                                pending_runs.append(control.pending_run)
                            if control.activated_skill is not None:
                                # Only the active-set is tracked here (it drives tool
                                # narrowing). The skill's procedure travels in the
                                # tool result itself -- no extra message is injected,
                                # see execute_control_tool.
                                active_skills.append(control.activated_skill)
                            if control.rendered_component is not None and run_id is not None:
                                rendered_components.append(control.rendered_component)
                                await publish_run_content(
                                    db,
                                    tenant_id=tenant_id,
                                    agent_id=agent.id,
                                    event={
                                        "type": "run.component_rendered",
                                        "data": {
                                            "run_id": str(run_id),
                                            **control.rendered_component,
                                        },
                                        "source": f"oc8/run/{run_id}",
                                    },
                                )
                            if control.todos is not None:
                                # Slice-assign (not `todos = control.todos`): this
                                # closure only ever mutates the outer `todos` list
                                # in place, the same convention as pending_runs/
                                # rendered_components above -- a rebind here would
                                # need `nonlocal` and every RunResult below already
                                # closes over the one list object.
                                todos[:] = control.todos
                                if run_id is not None:
                                    # Same reasoning as run.component_rendered above:
                                    # an already-open Live Log tab's `useRun` cache
                                    # is otherwise stuck with whatever todos existed
                                    # at its initial GET fetch, since nothing else
                                    # refetches or polls it.
                                    await publish_run_content(
                                        db,
                                        tenant_id=tenant_id,
                                        agent_id=agent.id,
                                        event={
                                            "type": "run.todos_updated",
                                            "data": {
                                                "run_id": str(run_id),
                                                "todos": control.todos,
                                            },
                                            "source": f"oc8/run/{run_id}",
                                        },
                                    )
                            if (
                                tool_error is None
                                and not output.startswith("ERROR:")
                                and tc.name in {"request_decision", "ask_user"}
                            ):
                                record_decision(
                                    harness.state.ledger,
                                    tool=tc.name,
                                    # A structured ask has no `question`; its
                                    # readable text is the outcome itself.
                                    question=str(
                                        tc.arguments.get("question")
                                        or (control.output if control.questions else "")
                                    ),
                                    step=harness.state.step_no,
                                )
                            if control.suspend == "waiting_for_input":
                                task.state = "waiting_for_input"
                                step_tool_wait_ms += int(
                                    (
                                        dt.datetime.now(dt.UTC) - _tool_call_started_at
                                    ).total_seconds()
                                    * 1000
                                )
                                await _finish_step_timing(step_rec, step_tool_wait_ms)
                                return RunResult(
                                    task.id,
                                    agent.id,
                                    "waiting_for_input",
                                    control.output,
                                    tool_trace,
                                    steps,
                                    pending_runs,
                                    rendered_components,
                                    todos,
                                    step_timings,
                                    pending_questions=control.questions,
                                    contains_restricted=contains_restricted,
                                )
                            if control.suspend == "waiting_for_approval":
                                # offer_direct_access asked the person (§3 step
                                # 2). The offer and this park commit in the
                                # executor's one transaction, so nobody can
                                # decide it before the run is parked; the
                                # executor's requeue_if_already_decided guards
                                # the rest. Logged like a held write's park.
                                tool_trace.append(
                                    {
                                        "tool": tc.name,
                                        "id": tc.id,
                                        "arguments": tc.arguments,
                                        "result": control.output[:300],
                                        "decision": "require_approval",
                                        "step": steps,
                                        "connection": None,
                                        "state": "awaiting_approval",
                                    }
                                )
                                await _live_tool_call(tool_trace[-1])
                                checkpoint_trace_delta.append(tool_trace[-1])
                                task.state = "waiting_for_approval"
                                await settle_agent_status(db, agent, "waiting_for_approval")
                                await _finish_step_timing(step_rec, step_tool_wait_ms)
                                return RunResult(
                                    task.id,
                                    agent.id,
                                    "waiting_for_approval",
                                    control.output,
                                    tool_trace,
                                    steps,
                                    pending_runs,
                                    rendered_components,
                                    todos,
                                    step_timings,
                                    contains_restricted=contains_restricted,
                                )
                        elif simulated is not None:
                            # Recorded, not run: the model reads the simulated
                            # result as the tool's answer.
                            output = simulated.output
                            source = "oc8"
                            _tool_call_dispatched = False
                        elif approval_lost:
                            # A racing request used it: the call does not run.
                            output = f"ERROR: {_APPROVAL_USED}"
                            source = "oc8"
                            tool_error = ToolError(kind="deny", message=_APPROVAL_USED)
                            _tool_call_dispatched = False
                        elif decision.effect is Effect.DENY or server is None:
                            reason = decision.reason or "no tool server available"
                            output = f"ERROR: {reason}"
                            denied = tool_denied(
                                decision,
                                frame=frame,
                                agent=agent,
                                narrowing=pinned["narrowing"] or {},
                                conn=owner
                                or (
                                    mcp_conn
                                    if mcp_conn is not None and mcp_conn.name == call_key
                                    else None
                                ),
                            )
                            if denied is not None:
                                # The PDP's reason stays on the call record;
                                # the model reads the sentence it can pass on.
                                denial_record_reason = reason
                                reason = denied.sentence()
                                output = denied.model_message()
                                if run_row is not None:
                                    await record_tool_denied(db, run_row, denied)
                            source = "oc8"
                            tool_error = ToolError(kind="deny", message=reason)
                            _tool_call_dispatched = False
                        elif (
                            blast_refusal := await check_blast_radius(
                                db,
                                tenant_id=tenant_id,
                                run_id=run_id,
                                frame=frame,
                                identities=identities,
                            )
                        ) is not None:
                            output = blast_refusal
                            source = "oc8"
                            tool_error = ToolError(
                                kind="deny",
                                message=blast_refusal.removeprefix("ERROR: ").strip(),
                            )
                            _tool_call_dispatched = False
                        elif (
                            claim_refusal := await claim_write(
                                db,
                                tenant_id=tenant_id,
                                run_id=run_id,
                                agent_id=agent.id,
                                identities=identities,
                                label=record_label,
                                taken=claimed,
                            )
                        ) is not None:
                            output = claim_refusal
                            source = "oc8"
                            tool_error = ToolError(
                                kind="deny",
                                message=claim_refusal.removeprefix("ERROR: ").strip(),
                            )
                            _tool_call_dispatched = False
                        elif (
                            outward := await check_outward(
                                db,
                                tenant_id=tenant_id,
                                task_id=task.id,
                                tc=auth_tc,
                                connection_id=_conn_id(call_key),
                                focus_spec=call_focus,
                                outward_tools=call_outward,
                                skip_spec=(
                                    call_config.get("outward_skip_spec")
                                    if isinstance(call_config, dict)
                                    else None
                                ),
                                # A person approved this very call: their
                                # decision, not a repeat to refuse (E2E N1).
                                approved=_approved(tc.id, this_call) or not may_answer,
                                reader=(
                                    reader := await _stored_reader(
                                        data_check, auth_tc.name, call_key
                                    )
                                    if writes or auth_tc.name in (call_outward or ())
                                    else Reader()
                                ),
                            )
                        ).refusal is not None:
                            # Before the call, not after: the point is that the
                            # recipient is not reached twice, and a check that ran
                            # afterwards could only report it.
                            output = outward.refusal
                            source = "oc8"
                            tool_error = ToolError(
                                kind="deny",
                                message=outward.refusal.removeprefix("ERROR: ").strip(),
                            )
                            _tool_call_dispatched = False
                        elif (
                            usage_hold := await reserve_usage(
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool_key=call_key,
                                # Through a grant, the departments' policies
                                # decide the call, so theirs count it too. A
                                # replay is not a new call: it gets its first
                                # result back, even at the limit, and counts
                                # nothing.
                                limits=(
                                    ()
                                    if (
                                        early_replay := await replay_for(
                                            db,
                                            tenant_id=tenant_id,
                                            task_id=task.id,
                                            tc=tc,
                                            connection_id=_conn_id(call_key),
                                            writes=writes and may_answer,
                                            reader=reader,
                                            idempotent=idempotent,
                                            approval=_yes(tc.id, this_call),
                                        )
                                    )
                                    is not None
                                    else _granted_limits(
                                        direct_view,
                                        call_key,
                                        auth_tc.name,
                                        config=call_config,
                                        arguments=auth_tc.arguments,
                                    )
                                    if direct_call
                                    else _limits(
                                        call_key,
                                        auth_tc.name,
                                        tier=call_tier,
                                        right=required_right(auth_tc.name, call_scopes),
                                        config=call_config,
                                        arguments=auth_tc.arguments,
                                    )
                                ),
                            )
                        ).refusal is not None:
                            # Last before the call: anything refused above
                            # never used up the agent's budget.
                            await record_limit_refusal(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool=tc.name,
                                arguments=tc.arguments,
                                refusal=usage_hold.refusal,
                                link=audit_link,
                                originating_operator=originating_operator,
                            )
                            output = usage_hold.refusal
                            source = "oc8"
                            tool_error = ToolError(
                                kind="deny",
                                message=usage_hold.refusal.removeprefix("ERROR: ").strip(),
                            )
                            _tool_call_dispatched = False
                        else:
                            # Live-log which record the agent is working on, from
                            # the connection's own focus_spec (a plugin supplies
                            # it; the core names nothing software-specific).
                            focus = describe_call(
                                auth_tc.name, tc.arguments, call_focus, call_config
                            )
                            if focus is not None:
                                await note_focus(
                                    db,
                                    tenant_id=tenant_id,
                                    agent_id=agent.id,
                                    task_id=task.id,
                                    focus=focus,
                                    specific=names_a_record(
                                        auth_tc.name, tc.arguments, call_focus, call_config
                                    ),
                                    cache_hit=cached_result is not None,
                                    record_url=await _record_url(
                                        auth_tc.name,
                                        tc.arguments,
                                        call_key,
                                        call_focus,
                                        call_config,
                                    ),
                                )
                            replay = early_replay
                            if replay is not None:
                                # The first result again, not a new call (and
                                # counted nothing: see the reservation above).
                                output = replay
                            elif may_answer and not await _claim_at_dispatch(tc.id, this_call):
                                # The approval is claimed here, just before the
                                # call, after everything that may still refuse
                                # it -- a refused call keeps it. Lost to a
                                # racing request, the call does not run.
                                await usage_hold.settle(succeeded=False)
                                output = f"ERROR: {_APPROVAL_USED}"
                                source = "oc8"
                                tool_error = ToolError(kind="deny", message=_APPROVAL_USED)
                                _tool_call_dispatched = False
                            else:
                                # Whether the call reached the tool: only one
                                # that never did gives its count back.
                                _reached_tool = True
                                if tc.id in precomputed_outputs:
                                    (
                                        output,
                                        _,
                                        _precomputed_duration_ms,
                                        tool_error,
                                    ) = precomputed_outputs.pop(tc.id)
                                else:
                                    try:
                                        await _require_login(data_check, auth_tc.name, call_key)
                                        output = await server.call(tc.name, tc.arguments)
                                    except ElicitationNeeded as exc:
                                        if rehearsal:
                                            # Nobody answers during a test run.
                                            simulated = human_wait("user")
                                            output = simulated.output
                                            _tool_call_dispatched = False
                                        else:
                                            if run_id is not None:
                                                parked = await db.get(m.AgentRun, run_id)
                                                if parked is not None:
                                                    parked_ctx = dict(parked.context or {})
                                                    parked_ctx["pending_elicitation"] = {
                                                        # The connection this call ran
                                                        # on, not the run's first one.
                                                        "connection": call_key or "",
                                                        "tool": tc.name,
                                                        "arguments": dict(tc.arguments),
                                                        "question": exc.message,
                                                        "claimed": [list(c) for c in claimed],
                                                        **_skill_snapshot(),
                                                    }
                                                    parked.context = parked_ctx
                                            # Not done yet: it runs (and counts)
                                            # once the question is answered.
                                            await usage_hold.settle(succeeded=False)
                                            task.state = "waiting_for_input"
                                            await _finish_step_timing(step_rec, step_tool_wait_ms)
                                            return RunResult(
                                                task.id,
                                                agent.id,
                                                "waiting_for_input",
                                                exc.message,
                                                tool_trace,
                                                steps,
                                                pending_runs,
                                                rendered_components,
                                                todos,
                                                step_timings,
                                                contains_restricted=contains_restricted,
                                            )
                                    except Exception as exc:  # surface tool errors to the model
                                        if rehearsal and isinstance(exc, ConnectionRequired):
                                            # A missing account would ask the
                                            # person to connect it.
                                            simulated = human_wait("account")
                                            output = simulated.output
                                            _tool_call_dispatched = False
                                        else:
                                            tool_error = classify_exception(
                                                exc,
                                                duration_s=(
                                                    dt.datetime.now(dt.UTC) - _tool_call_started_at
                                                ).total_seconds(),
                                            )
                                            output = f"ERROR: {exc}"
                                        _reached_tool = may_answer and not never_reached_the_tool(
                                            exc
                                        )
                                        created_nothing = changed_nothing(exc)
                                # A call that reached the tool counts, even if it
                                # failed: the far system may have acted first.
                                await usage_hold.settle(succeeded=_reached_tool)
                                await remember_outward(
                                    db,
                                    tenant_id=tenant_id,
                                    task_id=task.id,
                                    target=outward.target,
                                    connection_id=_conn_id(call_key),
                                    output=output,
                                    account=_ran_on(call_key),
                                )
                                await record_for(
                                    db,
                                    tenant_id=tenant_id,
                                    task_id=task.id,
                                    tc=tc,
                                    connection_id=_conn_id(call_key),
                                    writes=writes,
                                    output=output,
                                    idempotent=idempotent,
                                    account=_ran_on(call_key),
                                    approval=_yes(tc.id, this_call),
                                )
                                if _tool_call_dispatched:
                                    await touches.note_touch(
                                        db,
                                        run=run_row,
                                        conn=_conn_named(call_key),
                                        login=_ran_on(call_key),
                                        tool=auth_tc.name,
                                        arguments=tc.arguments,
                                        result=output,
                                    )
                            # After the replay record (it stays raw) and before
                            # shaping (the fence wraps the links too); a replay
                            # passes here as well, so a resume sees the same links.
                            if tool_error is None and not output.startswith("ERROR:"):
                                overview = await overviews.overview_for(
                                    db,
                                    run=run_row,
                                    agent=agent,
                                    conn=_conn_named(call_key),
                                    login=_ran_on(call_key),
                                    tool=auth_tc.name,
                                    arguments=tc.arguments,
                                    result=output,
                                )
                                output, issued = await enrich_and_remember(
                                    db,
                                    tenant_id=tenant_id,
                                    scope=links_scope,
                                    ctx=await _link_ctx(call_key),
                                    tool_name=auth_tc.name,
                                    arguments=tc.arguments,
                                    output=output,
                                )
                                output, cite = await number_records(
                                    db,
                                    run=run_row,
                                    conn=_conn_named(call_key),
                                    login=_ran_on(call_key),
                                    check=data_check,
                                    tool=auth_tc.name,
                                    arguments=tc.arguments,
                                    output=output,
                                    issued=issued,
                                )
                                if issued and writes:
                                    await note_approved_result(
                                        db,
                                        tenant_id=tenant_id,
                                        task_id=task.id,
                                        tool_names=(tc.name, auth_tc.name),
                                        arguments=tc.arguments,
                                        urls=issued,
                                    )
                        if created_nothing or not _tool_call_dispatched:
                            await give_back_created(
                                db, tenant_id=tenant_id, run_id=run_id, taken=claimed
                            )
                        succeeded = tool_error is None and not output.startswith("ERROR:")
                        read_via_grant = (
                            direct_read_conn is not None and decision.effect is Effect.ALLOW
                        )
                        if (
                            (direct_call or read_via_grant)
                            and _tool_call_dispatched
                            and run_row is not None
                        ):
                            # Audited "on behalf of", counted when it worked;
                            # a failing call keeps the grant (§9, §11). The
                            # Copilot's read_resource counts like a read tool.
                            reached = (
                                direct_read_conn.name
                                if direct_read_conn is not None and not direct_call
                                else call_key or ""
                            )
                            direct_nudge = await _direct.note_direct_action(
                                db,
                                run=run_row,
                                tool_key=reached,
                                tool=auth_tc.name,
                                succeeded=succeeded,
                                own=reached in direct_view.own,
                            )
                        # harness.shape() below prepends a "[step N/max · ...]"
                        # stamp to EVERY shaped result, so the reassigned
                        # `output` no longer starts with a literal "ERROR:"
                        # even for a genuine dispatched failure. call_state_for
                        # needs the pre-stamp text to tell "failed" from
                        # "done" -- `succeeded` just above is computed from
                        # this same unshaped value.
                        _tool_call_output_for_state = output
                        procs = _active_procedures(active_skills)
                        before_sat = _satisfied_map(procs, harness)
                        if succeeded:
                            record_tool(harness.state.ledger, tc.name)
                            # The host (or search) a person approved, once
                            # reached: later calls to it this run pass.
                            if (
                                harness.note_web_access(
                                    auth_tc,
                                    core=is_core_call(auth_tc.name, routed=auth_tc.name != tc.name),
                                )
                                and run_row is not None
                            ):
                                # Kept on the run, so a resumed leg passes too.
                                await merge_context(
                                    db,
                                    run_row,
                                    {WEB_SCOPES_CONTEXT_KEY: sorted(harness.state.web_scopes)},
                                )
                            # Under the connection the call RAN on -- the key
                            # the gate reads it back under -- not the run's
                            # single bound `mcp_conn`: a Copilot's granted
                            # connections (and any multi-connection agent's)
                            # have none.
                            note_accesses(
                                harness.state.ledger,
                                access_identities,
                                connection=call_key or "oc8",
                                label=record_label,
                                step_no=harness.state.step_no,
                                wrote=writes,
                                tool=tc.name,
                                exempt_unverified=(
                                    gate_verdict is not None
                                    and gate_verdict.tier == "outward"
                                    and tc.name == gated_tool_name
                                ),
                            )
                            if (
                                gate_verdict is not None
                                and gate_verdict.tier == "outward"
                                and tc.name == gated_tool_name
                            ):
                                record_outward(
                                    harness.state.ledger,
                                    connection=connection_key or "oc8",
                                    tool=tc.name,
                                    target=str(
                                        tc.arguments.get("target") or tc.arguments.get("to") or ""
                                    ),
                                    step=harness.state.step_no,
                                )
                            if tc.name == "write_output_file":
                                record_file(
                                    harness.state.ledger,
                                    str(tc.arguments.get("filename", "")),
                                )
                        after_sat = _satisfied_map(procs, harness)
                        flip_lines = newly_satisfied_lines(
                            skills=procs, before=before_sat, after=after_sat
                        )
                        shaped = harness.shape(
                            tc,
                            output,
                            max_steps=max_steps,
                            tz=tz,
                            source=source,
                            error=tool_error,
                            tier=gate_verdict.tier if gate_verdict is not None else None,
                            answer_next=limit_wrap_up_due,
                        )
                        output = shaped.output
                        shaped.reminders.extend(flip_lines)
                        if succeeded and shaped.spill is not None:
                            record_file(harness.state.ledger, shaped.spill.filename)
                        if shaped.spill is not None and run_id is not None:
                            try:
                                await persist_spill(
                                    db,
                                    tenant_id=tenant_id,
                                    run_id=run_id,
                                    spill=shaped.spill,
                                )
                            except Exception:
                                logger.exception(
                                    "run %s: spill persistence escaped safe boundary", run_id
                                )
                        if auto_cfg is not None and (
                            output.startswith("ERROR:") or not (output or "").strip()
                        ):
                            # One-way escalate for the rest of the run; next
                            # resolve_auto_config honours the latch.
                            bumped = await escalate_auto_router(
                                db,
                                auto_cfg,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                run=run_row,
                                agent=agent,
                                reason=(
                                    "tool_error"
                                    if output.startswith("ERROR:")
                                    else "empty_tool_result"
                                ),
                                messages=messages,
                                tools=_offered(),
                                turn_text=route_turn_text,
                                attached_chars=route_attached_chars,
                                use_affinity=route_affinity,
                                needs_vision=_needs_vision(),
                                contains_restricted=contains_restricted,
                            )
                            if bumped is not None:
                                model_config, _decision = bumped
                                provider = model_config.provider
                                model = model_config.model
                                model_locality = model_config.locality
                        _tool_call_entry: dict[str, Any] = {
                            "id": tc.id,
                            "tool": tc.name,
                            "arguments": kept_arguments(
                                tc.name,
                                tc.arguments,
                                core=is_core_call(auth_tc.name, routed=auth_tc.name != tc.name),
                            ),
                            "result": output[:300],
                            "step": steps,
                            "connection": call_key,
                            "state": call_state_for(
                                _tool_call_output_for_state, dispatched=_tool_call_dispatched
                            ),
                        }
                        if (sent_id := message_id_of(_tool_call_output_for_state)) is not None:
                            # From the whole output: `result` is cut.
                            _tool_call_entry[MESSAGE_ID_KEY] = sent_id
                        if _tool_call_dispatched and created_nothing:
                            _tool_call_entry[CHANGED_NOTHING_KEY] = True
                        if _tool_call_dispatched:
                            _tool_call_entry["startedAt"] = _tool_call_started_at.isoformat()
                            _tool_call_entry["durationMs"] = (
                                _precomputed_duration_ms
                                if _precomputed_duration_ms is not None
                                else int(
                                    (
                                        dt.datetime.now(dt.UTC) - _tool_call_started_at
                                    ).total_seconds()
                                    * 1000
                                )
                            )
                            step_tool_wait_ms += int(_tool_call_entry["durationMs"])
                        if direct_call and direct_run is not None:
                            # Run log: whom the Copilot acted for (§8).
                            _tool_call_entry["actingMember"] = str(direct_run.member_id)
                        if not _tool_call_dispatched:
                            _tool_call_entry["reason"] = denial_record_reason or (
                                tool_error.message if tool_error is not None else None
                            )
                        if simulated is not None:
                            # Not run, not refused either: the run carried on
                            # as if it had worked.
                            _tool_call_entry.pop("reason", None)
                            _tool_call_entry = mark_simulated(
                                {**_tool_call_entry, "state": "done"}, simulated
                            )
                        # Not dispatched (a refusal, a replay, a deny) -> the approval it
                        # set aside is free again for an identical call; dispatched, it
                        # was claimed already.
                        reserved.pop(tc.id, None)
                        tool_trace.append(_tool_call_entry)
                        if _tool_call_dispatched and (
                            decision.effect is Effect.ALLOW or ran_despite_denial
                        ):
                            # With the trace entry, so call and result commit
                            # together. Sequential even for a parallel read
                            # batch, so the chain keeps the calls' order.
                            await audit_tool_result(
                                db,
                                tenant_id=tenant_id,
                                agent_id=agent.id,
                                tool=tc.name,
                                link=audit_link,
                                connection=None if control is not None else call_key,
                                ok=succeeded,
                                duration_ms=int(_tool_call_entry["durationMs"]),
                                originating_operator=originating_operator,
                                detail=control.result_detail if control is not None else None,
                            )
                        await _live_tool_call(tool_trace[-1])
                        messages.append(
                            NeutralMessage(
                                role="tool",
                                content=overviews.with_overview(output, cite, overview),
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        for reminder in shaped.reminders:
                            messages.append(NeutralMessage(role="user", content=reminder))
                        if direct_nudge:
                            messages.append(
                                NeutralMessage(role="user", content=_direct.DIRECT_ACTION_NUDGE)
                            )
                        checkpoint_trace_delta.append(tool_trace[-1])
                        step_had_tool_error = step_had_tool_error or tool_error is not None
                        post_event = (
                            "PostToolUseFailure" if tool_error is not None else "PostToolUse"
                        )
                        await _claude_event(
                            tenant_id,
                            post_event,
                            tool_result(
                                tool_name=tc.name,
                                tool_input=_for_hooks(tc, auth_tc),
                                result=output,
                                **_hook_ctx(),
                            ),
                            tool_name=tc.name,
                        )
                        checkpoint = await maybe_checkpoint(
                            db,
                            tenant_id=tenant_id,
                            agent_id=agent.id,
                            task_id=task.id,
                            anchor=anchor,
                            tool_trace_delta=checkpoint_trace_delta,
                            tokens_since_checkpoint=tokens_since_checkpoint,
                            force=False,
                            contains_restricted=contains_restricted,
                        )
                        if checkpoint is not None:
                            checkpoint_trace_delta = []
                            tokens_since_checkpoint = 0

                if turn_viewed:
                    messages.append(
                        NeutralMessage(
                            role="user",
                            content=view_images.viewed_images_parts(
                                view_images.queue_viewed_images([], turn_viewed)
                            ),
                        )
                    )
                    view_images.cap_viewed_image_parts(messages)
                    turn_viewed.clear()

                if cached_result is None and step_had_tool_error:
                    await cache_flow.invalidate(key)

                await _finish_step_timing(step_rec, step_tool_wait_ms)

            task.state = "done"
            limit_output = STEP_LIMIT_OUTPUT
            if limit_wrap_up_due and run_row is not None:
                # A chat turn answers with what it found instead of the bare
                # line; the marker keeps the step-limit end readable.
                if (stopped := await _stopped()) is not None:
                    return stopped
                await merge_context(db, run_row, {ENDED_REASON_KEY: STEP_LIMIT})
                limit_output = await vet_answer_links(
                    db, tenant_id=tenant_id, scope=links_scope, text=await _wrap_up_answer()
                )
                steps += 1
            await maybe_checkpoint(
                db,
                tenant_id=tenant_id,
                agent_id=agent.id,
                task_id=task.id,
                anchor=anchor,
                tool_trace_delta=checkpoint_trace_delta,
                tokens_since_checkpoint=tokens_since_checkpoint,
                force=True,
                contains_restricted=contains_restricted,
            )
            await _claude_event(tenant_id, "Stop", _hook_ctx())
            return RunResult(
                task.id,
                agent.id,
                "done",
                limit_output,
                tool_trace,
                steps,
                pending_runs,
                rendered_components,
                todos,
                step_timings,
                contains_restricted=contains_restricted,
            )

        def _offerable(listed: list[NeutralTool], conn: m.McpConnection) -> list[NeutralTool]:
            # Offered only what the gate would let through
            # (oc8.guardrails.runtime.offers): the assignment, the admin floor,
            # and no unconditional `never` rule. Listing the server's whole
            # surface offered tools every call of which is denied (live
            # 2026-11-13: mail_* on a frame that grants files only). Filtered
            # before routes are built, so a withheld tool never forces another
            # system's twin to be qualified.
            scopes = _mcp_auth(conn).tool_scopes
            cfg = conn.config if isinstance(conn.config, dict) else {}
            if agent.is_tenant_assistant:
                # The Copilot's tools are its grants' -- the person's
                # departments, intersected with its own pinned narrowing. A
                # bulk tool needs the single one it stands for as well.
                return [
                    t
                    for t in listed
                    if all(
                        offers_direct(
                            initial_direct,
                            connection_key=conn.name,
                            tool=tool,
                            scopes=scopes,
                            narrowing=pinned["narrowing"] or {},
                        )
                        for tool in {t.name, stands_for(cfg, t.name) or t.name}
                    )
                ]
            return [
                t
                for t in listed
                if guardrail_runtime.offers_listed(
                    guardrail_ctx,
                    connection=conn.name,
                    tool=t.name,
                    scopes=scopes,
                    config=cfg,
                    annotations=t.annotations,
                )
            ]

        async def _run_with_session_end() -> RunResult:
            try:
                if toolset is not None:
                    # The coding toolset answers to its own frame key: the same
                    # rule as a connection, so a read-only or `only`-narrowed
                    # `coding` grant is not offered fs_write/shell_run.
                    coding = [
                        t
                        for t in toolset.tools
                        if guardrail_runtime.offers_listed(
                            guardrail_ctx,
                            connection=CODING_FRAME_KEY,
                            tool=t.name,
                            scopes=tool_scopes,
                            config=connection_config,
                            annotations=t.annotations,
                        )
                    ]
                    return await loop(coding, toolset)

                startup_missing: list[ConnectionRequired] = []
                startup_refused: list[str] = []

                def _note_unavailable(conn: m.McpConnection, exc: BaseException) -> None:
                    entry = _startup_entry(conn.name, exc)
                    reason = str(entry["reason"])
                    startup_unavailable.append(entry)
                    messages.append(
                        NeutralMessage(
                            role="user",
                            content=unavailable_sentence(conn.name, reason),
                        )
                    )
                    if isinstance(exc, PermissionError) or (
                        isinstance(exc, ConnectionRequired) and exc.reason == "blocked"
                    ):
                        startup_refused.append(conn.name)
                    if isinstance(exc, ConnectionRequired):
                        # Expected: an account this run lacks. One line, not
                        # a traceback per run (E2E N3).
                        startup_missing.append(exc)
                        logger.info(
                            "connection %s (%s) not available to this run: %s",
                            conn.name,
                            conn.id,
                            reason,
                        )
                        return
                    logger.warning(
                        "connection %s (%s) offers no tools right now; the rest stay available",
                        conn.name,
                        conn.id,
                        exc_info=True,
                    )

                if not extra_conns or not startup_box:
                    return await loop([], None)
                # Opened concurrently since before the preamble (mcp_warm);
                # a failure is reported here, in the connections' order.
                sessions: dict[str, Any] = {}
                tools_by_connection: dict[str, list[NeutralTool]] = {}
                auth_by_connection: dict[str, _McpAuth] = {}
                for opened in await startup_box[0].claim():
                    conn = opened.conn
                    if opened.error is not None:
                        _note_unavailable(conn, opened.error)
                        continue
                    cfg = conn.config if isinstance(conn.config, dict) else {}
                    try:
                        offered = _offerable(apply_tool_notes(opened.session.tools, cfg), conn)
                    except Exception as exc:
                        _note_unavailable(conn, exc)
                        continue
                    conns_by_key[conn.name] = conn
                    sessions[conn.name] = opened.session
                    tools_by_connection[conn.name] = offered
                    withheld_tools[conn.name] = {t.name for t in opened.session.tools} - {
                        t.name for t in offered
                    }
                    auth_by_connection[conn.name] = _mcp_auth(conn)
                await _ask_for_startup_accounts(
                    db, run_row, startup_missing, opened_any=bool(sessions)
                )
                if run_row is not None:
                    # What an earlier leg noted about their logins is not why.
                    for name in startup_refused:
                        await clear_tool_notice(db, run_row, name)
                if not sessions:
                    return await loop([], None)
                single = len(extra_conns) == 1
                if single:
                    only = extra_conns[0]
                    noted = tools_by_connection[only.name]
                    # A tool named like a core one is offered qualified, as
                    # with several connections (see build_routes' `reserved`):
                    # a bare core name must only ever reach the core tool.
                    if not any(t.name in CONTROL_TOOL_NAMES for t in noted):
                        return await loop(noted, sessions[only.name])
                routed = RoutedToolset(
                    sessions,
                    tools_by_connection,
                    auth_by_connection=auth_by_connection,
                    reserved=CONTROL_TOOL_NAMES,
                )
                ended = await loop(routed.tools, routed)
                if single:
                    return ended
                await _ask_after_idle_run(
                    db,
                    run_row,
                    startup_unavailable,
                    status=ended.status,
                    calls=ended.tool_calls,
                    output=ended.output or "",
                )
                return ended
            finally:
                if session_state["started"]:
                    await _claude_event(tenant_id, "SessionEnd", _hook_ctx())

        # Every MCP call of this run keeps its binary results as this run's
        # files and resolves file arguments against them (agent/run_files.py).
        with bind_run_files(RunFiles.of(run_row) if run_row is not None else None):
            result = await _run_with_session_end()
        if run_row is not None and result.status in ("waiting_for_approval", "waiting_for_input"):
            # The next leg starts a fresh conversation: the newest images the
            # agent viewed are kept on the run, for that leg to see again.
            carry = view_images.carry_viewed_image_parts(messages, unshown_viewed)
            if carry:
                await merge_context(db, run_row, {view_images.CARRIED_KEY: carry})
        # The model the leg ended on: an Auto run's last concrete one.
        result.context_window_tokens = resolve_caps(
            model_config.params if model_config is not None else None
        ).context_window_tokens
        result.model = model
        return result

    with get_tracer().start_as_current_span("agent.run") as span:
        span.set_attribute("tenant_id", str(tenant_id))
        span.set_attribute("agent_id", str(agent.id))
        try:
            result = await _run()
        finally:
            for startup in startup_box:
                await startup.aclose()
        span.set_attribute("status", result.status)
        return result
