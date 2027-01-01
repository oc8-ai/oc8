"""Control-plane internal API for an ISOLATED agent run (§8.1/§8.3).

An agent runs as a thin, stateless shell in its own container. It holds NO
secrets — not a provider key, not an MCP credential, not the secret-store KEK.
Every privileged step is done HERE, in the trusted control plane, and driven by
the shell over these endpoints with a short-lived, run-scoped agent token:

- POST /internal/agent/step  -> one model turn (Model Router holds the keys)
- POST /internal/agent/tool  -> authorize + execute one tool (creds resolved here)
- POST /internal/agent/finish-> record the terminal result

The run transcript lives in the run row (control plane), so the endpoints are
stateless and the container carries only the loop, never the data.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import datetime as dt
import hashlib
import json
import logging
import posixpath
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel
from python_multipart.multipart import MultipartParser, parse_options_header
from sqlalchemy import Text, and_, cast, func, literal_column, or_, select, text
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm.attributes import flag_modified

from oc8 import models as m
from oc8.agent import cache_flow, mcp_pool, mcp_warmup
from oc8.agent.bulk_calls import (
    changed_records,
    describe_call,
    names_a_record,
    record_identities,
    stands_for,
    the_record,
)
from oc8.agent.claims import give_back_created, pending_claims
from oc8.agent.control_tools import (
    CONTROL_TOOL_NAMES,
    FIND_TOOLS,
    READ_RESOURCE,
    ControlOutcome,
    audited_decision,
    execute_control_tool,
    fetch_url_offered,
    has_readable_context,
    has_released_knowledge,
    offered_tools,
    pinned_model_locality,
    runs_under_routine_denial,
    submit_result_tool,
    web_call_refusal,
    web_consent_now,
)
from oc8.agent.elicitation import ElicitationNeeded, arguments_with_answer
from oc8.agent.engine import _max_steps, is_assistant_chat_turn
from oc8.agent.harness import Harness, resolve_caps
from oc8.agent.harness.call_phases import PhaseClock
from oc8.agent.harness.calls import call_sig as _call_sig
from oc8.agent.harness.calls import unique_call_ids
from oc8.agent.harness.pipeline import GateVerdict
from oc8.agent.harness.procedures import (
    newly_satisfied_lines,
    procedure_haystack,
    satisfied_ids,
)
from oc8.agent.harness.prompts import compaction_instruction
from oc8.agent.harness.retrieval import select_completion_tools
from oc8.agent.harness.sdk import render_oc8_tools
from oc8.agent.harness.stages.a_compaction import (
    already_compacted_this_step,
    prompt_token_fallback,
    rebuild_transcript,
    should_compact,
)
from oc8.agent.harness.stages.a_masking import mask_observations
from oc8.agent.harness.stages.b_approval import strip_justification
from oc8.agent.harness.stages.b_authorize import NO_RECORD_VALUES, is_core_call
from oc8.agent.harness.stages.b_authorize import authorize as _authorize
from oc8.agent.harness.stages.b_blast_radius import check_blast_radius
from oc8.agent.harness.stages.b_claims import claim_write
from oc8.agent.harness.stages.b_clarify import (
    apply_clarification,
    clarification_prompt,
    parse_clarification,
    should_clarify,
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
from oc8.agent.harness.stages.c_spill import persist_spill
from oc8.agent.harness.step_timing import (
    finish_step,
    note_model,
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
    no_answer,
    route_terms,
    step_limit_wrap_up_applies,
    wrap_up_applies,
    wrap_up_messages,
    wrap_up_reply,
)
from oc8.agent.mcp_auth import declared_recipient_fields as _declared_recipient_fields
from oc8.agent.mcp_pool import CallTiming, changed_nothing, never_reached_the_tool
from oc8.agent.outward import outward_target
from oc8.agent.preamble import build_run_preamble
from oc8.agent.rehearsal import Simulated, decide_dispatch, human_wait, is_rehearsal
from oc8.agent.rehearsal import mark as mark_simulated
from oc8.agent.result_request import result_request_of
from oc8.agent.run_files import (
    FilePath,
    FileReferenceError,
    KeptFile,
    RunFiles,
    collect_kept_files,
    file_ids_of,
    pin_and_check_file_arguments,
    pin_file_arguments,
    safe_name,
)
from oc8.agent.run_limits import stop_reason
from oc8.agent.tool_notes import apply_tool_notes
from oc8.agent.tool_routing import build_routes, is_nobodys
from oc8.agent.view_images import CARRIED_KEY as CARRIED_IMAGES_KEY
from oc8.agent.view_images import (
    NO_VISION_TIER,
    VIEW_IMAGES,
    VISION_KEY,
    cap_stored_viewed_images,
    cap_viewed_images,
    carried_images_content,
    config_sees_images,
    drop_viewed_images,
    holds_images,
    model_sees_images,
    queue_viewed_images,
    viewed_images_content,
)
from oc8.agent.view_images import PENDING_KEY as PENDING_IMAGES_KEY
from oc8.agent.view_images import SOURCE as VIEWED_IMAGE_SOURCE
from oc8.agents.versioning import pinned_model_config_id, resolve_version
from oc8.api.deps import CurrentPrincipal, DbSession, unguarded
from oc8.approvals import publish_created, raise_approval
from oc8.approvals.changed_system import told_of_changed_system
from oc8.audit import append_event
from oc8.audit.tool_calls import audit_tool_result, kept_arguments, run_link, told_arguments
from oc8.authz.pdp import (
    Decision,
    Effect,
    classifies,
    required_right,
)
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.chat.files_kb import chat_has_files
from oc8.chat.modes import ChatMode, mode_from_context, mode_refusal
from oc8.chat.temporary import in_temporary_chat
from oc8.config import get_settings
from oc8.connections.access import ConnectionRequired
from oc8.connections.causal import rights_chat_door, rights_door
from oc8.connections.runtime_env import McpLaunchEnv, pool_launch, run_mcp_env
from oc8.connections.tool_connection import CONNECTED_KEY, lost_a_connection, with_listed
from oc8.connections.tool_denied import record_tool_denied, tool_denied
from oc8.conversations.outbound import MESSAGE_ID_KEY, message_id_of, record_outbound_call
from oc8.data_rights.asker import with_text_author
from oc8.data_rights.decide import (
    DATA_RIGHTS,
    DataCheck,
    Reader,
    SessionLogin,
    apply_check,
    check_data,
    login_key,
    no_access_text,
    open_login,
    stored_reader,
)
from oc8.data_rights.touched import inherit_from_files, store_notes
from oc8.edition.tools import EditionOffer, edition_offer, registered_edition_tool
from oc8.guardrails import lookup as guardrail_lookup
from oc8.guardrails import runtime as guardrail_runtime
from oc8.guardrails.card_rule import card_guardrail
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.runtime import GuardrailContext
from oc8.metering import record_usage
from oc8.metering.usage import usage_member_id
from oc8.modelrouter import (
    NeutralMessage,
    NeutralTool,
    ToolCall,
    get_model_router,
    stream_completion_with_fallback,
)
from oc8.modelrouter.accumulate import StreamTiming, accumulate_stream
from oc8.modelrouter.auto_router import AutoRouterError
from oc8.modelrouter.fallback import limit_reason
from oc8.modelrouter.keys import resolve_model_base_url
from oc8.modelrouter.router import LOCAL_MODEL_NEEDED, ClassificationViolation
from oc8.modelrouter.sampling import (
    budget_exhausted_message,
    bumped_for_length_retry,
    refusal_message,
    resolve_params,
    truncated_without_answer,
)
from oc8.modelrouter.streaming import StreamEndedEarly
from oc8.modelrouter.trim import overflow_tokens
from oc8.modelrouter.types import ImagePart, ModelParams, TextPart, with_prompt_cache_key
from oc8.observability import record_tool_phases
from oc8.previews.card import held_file_terms
from oc8.realtime.emit import (
    keep_off_the_feed,
    note_focus,
    publish_run_content,
    publish_run_reasoning_delta,
    publish_run_step_timing,
    publish_run_token_delta,
    publish_run_tool_call,
    record_activity,
    works_for_run,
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
from oc8.records.sources import number_records
from oc8.runtime.approval_resume import (
    Decisions,
    HeldCall,
    call_target,
    claim_approval,
    live_decisions,
    rejection_text,
    runs_as_asked,
    told_why,
    waits_as_asked,
)
from oc8.runtime.cancellation import run_stop
from oc8.runtime.ended import (
    ENDED_REASON_KEY,
    STEP_LIMIT,
    STEP_LIMIT_OUTPUT,
    WRAP_UP_ANSWER_KEY,
)
from oc8.runtime.input_files import INPUT_PATH, unique_input_name
from oc8.runtime.person import as_asked
from oc8.runtime.registry import BUILTIN_ISOLATED_RUNTIME_REF, runs_on_plugin, runs_shell_work
from oc8.runtime.run_context import append_tool_call, append_workspace_file, write_back_context
from oc8.runtime.start_phase import START_PHASES, clear_start_phase
from oc8.runtime.states import TERMINAL, RunState
from oc8.runtime.step_record import CHANGED_NOTHING_KEY, call_state_for, step_timing_dto
from oc8.skills.files import SKILL_FILES_KEY
from oc8.skills.runtime import LoadedSkill, instruction_block, load_assigned_skills
from oc8.storage import s3
from oc8.storage.attachments import (
    MAX_ATTACHMENT_BYTES,
    AttachmentTooLarge,
    UnsupportedContentType,
    content_type_for,
    store_attachment_bytes,
)
from oc8.tenants.activity import TenantInactive, tenant_may_run
from oc8.world import touches
from oc8.world.overview import overview_for, with_overview

router = APIRouter()
logger = logging.getLogger(__name__)
#: engine.py's `_clock`.
_clock = time.monotonic

RUN_SCOPE = "run:"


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


def _skill_files_path(ctx: Mapping[str, Any], skill: LoadedSkill) -> str | None:
    """Where ``skill``'s own files are in this run's container -- only for a
    skill the isolated runtime actually seeded (`runtime.isolated`)."""
    paths = ctx.get(SKILL_FILES_KEY)
    if not isinstance(paths, dict):
        return None
    path = paths.get(str(skill.skill_version_id))
    return str(path) if path else None


def _instruction_for(skill: LoadedSkill, harness: Harness, *, files_path: str | None = None) -> str:
    if not skill.definition.steps:
        return instruction_block(skill, files_path=files_path)
    slug = skill.definition.slug or skill.tool_name
    done = satisfied_ids(
        skill.definition.steps,
        harness.state.ledger,
        harness.state.procedure.get(slug),
    )
    return instruction_block(skill, done, files_path=files_path)


async def _run_for_token(
    run_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> m.AgentRun:
    """A run the calling agent token is scoped to. The token is kind=agent and
    carries `run:<id>` in its scopes; anything else is refused, so an isolated
    shell can only ever touch its own run."""
    if principal.kind != "agent" or f"{RUN_SCOPE}{run_id}" not in (principal.scopes or []):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "token not scoped to this run")
    run = await db.get(m.AgentRun, run_id)
    if run is None or run.tenant_id != principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    if is_rehearsal(run):
        # A test run leaves no line in the activity feed.
        keep_off_the_feed(db)
    works_for_run(db, run.id)
    return run


async def _isolated_run_for_token(
    run_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> m.AgentRun:
    """`_run_for_token` for the endpoints only the isolated runtime's shell
    drives (/step, /tool, /tools, POST /files, /finish). A runtime plugin's
    sandbox (a CLI harness) holds a token of the same kind for the tool
    gateway; it is refused here, by the runtime the run is PINNED to
    (`runs_on_plugin`). Only plugin runtimes are handed such a token."""
    run = await _run_for_token(run_id, db, principal)
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    pinned = await resolve_version(db, run, agent)
    if runs_on_plugin(agent, runtime_ref=pinned.get("runtime_ref")):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "this run does not execute on the isolated runtime"
        )
    return run


# --------------------------------------------------------------------- serde


def _content_to_json(content: str | list[Any]) -> str | list[dict[str, Any]]:
    """`NeutralMessage.content` round-trips through the run's JSONB `context`
    between every step of this endpoint's split /step + /tool request cycle
    (there is no in-memory loop here to hold it across calls, unlike the
    in-process engine). A list `content` can hold an `ImagePart`, whose `data`
    is raw `bytes` -- not JSON-serializable, and neither is the dataclass
    itself -- so it must become a plain, JSON-safe dict here before `ctx` is
    committed, and be reversed by `_content_from_json` below."""
    if isinstance(content, str):
        return content
    parts: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, ImagePart):
            image: dict[str, Any] = {
                "type": "image",
                "data": base64.b64encode(part.data).decode(),
                "content_type": part.content_type,
            }
            if part.viewed_path is not None:
                # What the transcript budget tells a viewed image apart by
                # (`oc8.agent.view_images.cap_viewed_images`).
                image["source"] = VIEWED_IMAGE_SOURCE
                image["path"] = part.viewed_path
            parts.append(image)
        else:
            parts.append({"type": "text", "text": part.text})
    return parts


def _content_from_json(content: Any) -> str | list[Any]:
    if isinstance(content, list):
        parts: list[Any] = []
        for p in content:
            if p.get("type") == "image":
                parts.append(
                    ImagePart(
                        data=base64.b64decode(p["data"]),
                        content_type=p["content_type"],
                        viewed_path=(
                            str(p.get("path", ""))
                            if p.get("source") == VIEWED_IMAGE_SOURCE
                            else None
                        ),
                    )
                )
            else:
                parts.append(TextPart(text=p.get("text", "")))
        return parts
    return str(content or "")


def _to_messages(raw: list[dict[str, Any]]) -> list[NeutralMessage]:
    out: list[NeutralMessage] = []
    for d in raw:
        out.append(
            NeutralMessage(
                role=d["role"],
                content=_content_from_json(d.get("content", "")),
                tool_calls=[
                    ToolCall(id=t["id"], name=t["name"], arguments=t.get("arguments", {}))
                    for t in d.get("tool_calls", [])
                ],
                tool_call_id=d.get("tool_call_id"),
                name=d.get("name"),
                replay_blocks=list(d.get("replay_blocks") or []),
            )
        )
    return out


def _stored_arguments(tc: ToolCall) -> dict[str, Any]:
    """Of a call in the transcript, which is kept with the run. The shell is handed what the
    model said, and sends that back."""
    return kept_arguments(tc.name, tc.arguments, core=is_core_call(tc.name, routed=False))


def _from_message(msg: NeutralMessage) -> dict[str, Any]:
    d: dict[str, Any] = {"role": msg.role, "content": _content_to_json(msg.content)}
    if msg.tool_calls:
        d["tool_calls"] = [
            {"id": t.id, "name": t.name, "arguments": _stored_arguments(t)} for t in msg.tool_calls
        ]
    if msg.tool_call_id:
        d["tool_call_id"] = msg.tool_call_id
    if msg.name:
        d["name"] = msg.name
    if msg.replay_blocks:
        d["replay_blocks"] = msg.replay_blocks
    return d


async def _load(
    db: DbSession, run: m.AgentRun
) -> tuple[m.Agent, m.Department | None, m.McpConnection | None, dict[str, Any]]:
    """The run's agent, department, bound connection -- and, last, the agent
    configuration the run executes under (`resolve_version`).

    Called afresh on every /step and /tool, so every behavioural field must be
    read off that 4th element and never off the live `agent` row: the row is
    the operator's working draft, and reading it here is exactly how a config
    change used to land between two tool calls of one run. Re-reading on each
    call is fine now, because what it resolves to is immutable. The
    department (and its frame) stays a live read on purpose -- tightening
    the tenant's ceiling must bite mid-run."""
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    cfg = await resolve_version(db, run, agent)
    dept = await db.get(m.Department, agent.department_id)
    conn = None
    mcp_id = run.context.get("mcp_connection_id")
    if mcp_id:
        from oc8.connections.tool_connection import connection_for_context

        conn = await connection_for_context(db, mcp_id)
    elif dept is not None:
        # The executor's own fallback (`_resolve_mcp_connection`): a row the
        # department still owns. Shared tool rows reach the run through the
        # policy (`mcp_gateway._connections` -> `integration_connections`).
        from oc8.connections.tool_connection import unconsolidated_connection

        conn = await unconsolidated_connection(db, department_id=dept.id)
    return agent, dept, conn, cfg


def _skill_assignments_mark() -> Any:
    """A fingerprint of every skill assignment that reaches the agent of the
    row it is selected with (its own, its department's, the tenant's;
    `skills.runtime.reaches_agent`): any assignment added, removed, enabled,
    disabled or pointed at another version changes it. Read with the agent,
    so a batch knows its memoised skills are still the agent's."""
    sa = m.SkillAssignment
    entry = func.concat_ws(
        "|",
        sa.id,
        sa.agent_id,
        sa.department_id,
        sa.skill_version_id,
        sa.enabled,
        sa.deleted_at,
        sa.updated_at,
        cast(sa.overrides, Text),
    )
    return (
        select(
            func.md5(
                func.coalesce(
                    func.string_agg(entry, aggregate_order_by(literal_column("','"), sa.id)), ""
                )
            )
        )
        .where(
            sa.tenant_id == m.Agent.tenant_id,
            or_(
                sa.agent_id == m.Agent.id,
                sa.department_id == m.Agent.department_id,
                and_(sa.agent_id.is_(None), sa.department_id.is_(None)),
            ),
        )
        .correlate(m.Agent)
        .scalar_subquery()
    )


def _owner_confirmations_mark() -> Any:
    """A fingerprint of what an owner's confirmation of the agent of the row
    it is selected with is read from (`confirmation.owner_confirmations`):
    its fixed tool bindings (who set them, the login or connection and that
    target's owner, the stored split) and its triggers (who created them,
    the stored split). Which skills an agent of a department with an owner
    runs (`held_skill_entries`) follows from these, the owner and
    `agent.confirmed_skills`; any of them changing changes the mark."""
    ata, trigger = m.AgentToolAccess, m.Trigger
    credential_owner = (
        select(m.Credential.owner_member_id)
        .where(m.Credential.id == ata.credential_id)
        .correlate(ata)
        .scalar_subquery()
    )
    oauth_owner = (
        select(m.OAuthConnection.owner_member_id)
        .where(m.OAuthConnection.id == ata.oauth_connection_id)
        .correlate(ata)
        .scalar_subquery()
    )
    binding = func.concat_ws(
        "|",
        ata.id,
        ata.mode,
        ata.set_by_member_id,
        ata.credential_id,
        ata.oauth_connection_id,
        credential_owner,
        oauth_owner,
        cast(ata.binding_split, Text),
    )
    bindings = (
        select(
            func.coalesce(
                func.string_agg(binding, aggregate_order_by(literal_column("','"), ata.id)), ""
            )
        )
        .where(ata.tenant_id == m.Agent.tenant_id, ata.agent_id == m.Agent.id)
        .correlate(m.Agent)
        .scalar_subquery()
    )
    entry = func.concat_ws(
        "|", trigger.id, trigger.created_by_member_id, cast(trigger.access_split, Text)
    )
    triggers = (
        select(
            func.coalesce(
                func.string_agg(entry, aggregate_order_by(literal_column("','"), trigger.id)), ""
            )
        )
        .where(trigger.tenant_id == m.Agent.tenant_id, trigger.agent_id == m.Agent.id)
        .correlate(m.Agent)
        .scalar_subquery()
    )
    return func.md5(func.concat_ws("#", bindings, triggers))


def _skills_mark(
    agent: m.Agent, dept: m.Department | None, assignments: str, confirmations: str
) -> str:
    """Everything the agent's skills are loaded from (`load_assigned_skills`)
    that a gate depends on: the assignments reaching it, the department's
    owner, the owner's confirmations and the set the owner last confirmed.
    A batch reloads its skills when this changes (`_ToolsBatch.skills`)."""
    confirmed = json.dumps(agent.confirmed_skills, sort_keys=True, default=str)
    owner = dept.owner_member_id if dept is not None else None
    return "|".join(
        [assignments, confirmations, str(owner), hashlib.md5(confirmed.encode()).hexdigest()]
    )


async def _live_state(
    db: DbSession, run: m.AgentRun
) -> tuple[m.Agent, m.Department | None, m.McpConnection | None, str]:
    """What the gates judge one /tool(s) call by, read afresh for every call:
    the agent, its department (and so the frame, the tenant's ceiling), the
    bound connection, and the mark of everything the agent's skills are
    loaded from (`_skills_mark`: its assignments, its department's owner and
    the owner's confirmations) its batch's skills are checked against.

    Read past the session's identity map (`populate_existing`), so a
    ceiling tightened, an agent moved or a connection changed by another
    request between two calls of one batch bites on the next call. Without
    it the batch read the rows as its first call had loaded them. The pinned
    configuration is not re-resolved here: what it resolves to is immutable
    (`_load`), so the batch resolves it once (`_tools_batch`)."""
    row = (
        await db.execute(
            select(m.Agent, m.Department, _skill_assignments_mark(), _owner_confirmations_mark())
            .outerjoin(m.Department, m.Department.id == m.Agent.department_id)
            .where(m.Agent.id == run.agent_id)
            .execution_options(populate_existing=True)
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    agent, dept, assignments, confirmations = row
    from oc8.connections.tool_connection import (
        connection_for_context,
        unconsolidated_connection,
    )

    conn = None
    mcp_id = run.context.get("mcp_connection_id")
    if mcp_id:
        conn = await connection_for_context(db, mcp_id, fresh=True)
    elif dept is not None:
        # The executor's own fallback, as in `_load`.
        conn = await unconsolidated_connection(db, department_id=dept.id, fresh=True)
    return agent, dept, conn, _skills_mark(agent, dept, str(assignments), str(confirmations))


def _mcp_params(conn: m.McpConnection) -> dict[str, Any]:
    cfg = conn.config if isinstance(conn.config, dict) else {}
    return cfg


def _taken_tool_names(ctx: Mapping[str, Any], skills: Sequence[LoadedSkill]) -> set[str]:
    """The names the agent's own tools hold on this run -- its MCP tools as
    advertised and as really named, and its skill tools. An edition tool of
    one of these names is never offered or dispatched."""
    taken = {
        str(raw["name"])
        for raw in ctx.get("tool_schemas", [])
        if isinstance(raw, dict) and raw.get("name")
    }
    routes = ctx.get("tool_routes")
    if isinstance(routes, dict):
        taken |= {str(name) for name in routes}
        taken |= {
            str(pair[1]) for pair in routes.values() if isinstance(pair, list) and len(pair) == 2
        }
    taken |= {s.tool_name for s in skills}
    return taken


#: The tools the isolated shell executes itself, before /tools ever sees them.
#: view_images only reads (image files of the workspace), but the same rule
#: holds: the shell acts on the call before /tools decides it.
_LOCAL_TOOLS = ("run_shell", "run_program", VIEW_IMAGES)


def _listed_schema(schemas: Any, advertised: str) -> dict[str, Any] | None:
    """The run's listing entry of the tool the model was offered as
    `advertised` (`ctx["tool_schemas"]`), or None."""
    return next(
        (
            raw
            for raw in (schemas if isinstance(schemas, list) else [])
            if isinstance(raw, dict) and raw.get("name") == advertised
        ),
        None,
    )


def _input_schema(schemas: Any, advertised: str) -> dict[str, Any] | None:
    """The input schema of the offered tool: which condition fields of the
    agent's rules apply to a call of it (None: unknown)."""
    entry = _listed_schema(schemas, advertised)
    if entry is None:
        return None
    raw = entry.get("inputSchema", entry.get("parameters"))
    return raw if isinstance(raw, dict) else None


async def _guardrails(
    db: DbSession,
    *,
    agent: m.Agent,
    pinned: Mapping[str, Any],
    dept: m.Department | None,
) -> GuardrailContext:
    """The agent's guardrail rules for this request (`oc8.guardrails.runtime`),
    on the run's pinned payload under the department frame as it is now --
    the same context the in-process engine builds once per run."""
    return await guardrail_runtime.request_guardrail_context(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        payload=pinned,
        frame=dept.frame if dept is not None else {},
        agent_threshold_eur=guardrail_runtime.threshold_of(agent.presentation),
    )


def _call_tier(
    tc: ToolCall,
    *,
    advertised: str,
    renamed: bool,
    conn: m.McpConnection | None,
    schemas: Any,
) -> RiskTier:
    """The call's risk tier, as the B gate tiers it (`_b_gate`)."""
    schema = _listed_schema(schemas, advertised)
    annotations = schema.get("annotations") if schema is not None else None
    return classify_tier(
        tc.name,
        scopes=_manifest_scopes(conn),
        config=_mcp_params(conn) if conn is not None else {},
        annotations=annotations if isinstance(annotations, dict) else None,
        arguments=tc.arguments,
        core=is_core_call(tc.name, routed=renamed),
    )


def _b_gate(
    harness: Harness,
    tc: ToolCall,
    *,
    advertised: str,
    renamed: bool,
    conn: m.McpConnection | None,
    pinned: Mapping[str, Any],
    active_skills: Sequence[LoadedSkill],
    schemas: Any,
    guardrails: GuardrailContext,
    rules_decided: bool = False,
    web_consent: frozenset[str] = frozenset(),
    web_refusal: str | None = None,
) -> GateVerdict:
    """The B risk gate's verdict on `tc` -- THE one computation of it.

    /tools and every place that has to know the verdict before /tools runs
    (local execution, a held call's re-run) call this, so the tier, config,
    annotations and arguments the gate sees are always those of the call that
    runs. `tc` carries the real tool name and the arguments as they will be
    sent; `advertised` is the name the model saw (annotations are listed under
    it); `renamed` says the route rewrote it to a connection's tool.
    `web_consent`: the web scopes the person approved themselves on this turn
    (`web_consent_now`); only a web call reads it. `web_refusal`: the
    web tool's own refusal of this call (`web_call_refusal`), denied with
    before anybody is asked. Only the core web tools are asked about: a
    renamed call is a connection's tool of the same name. `rules_decided`:
    the agent's rules already decided the call (B0), so the basic posture
    of `guardrails` is not asked again (`Harness.gate`).
    """
    cfg = _mcp_params(conn) if conn is not None else {}
    focus_spec = cfg.get("focus_spec") if isinstance(cfg.get("focus_spec"), dict) else None
    core = is_core_call(tc.name, routed=renamed)
    tier = _call_tier(tc, advertised=advertised, renamed=renamed, conn=conn, schemas=schemas)
    return harness.gate(
        tc,
        tier=tier,
        ledger=harness.state.ledger,
        connection=conn.name if conn is not None else "oc8",
        config=cfg,
        basic=guardrails.rules.basic,
        rules_decided=rules_decided,
        record_label=describe_call(tc.name, tc.arguments, focus_spec, cfg) or "",
        identity=None,
        identities=record_identities(tc.name, tc.arguments, focus_spec, cfg),
        procedures=_active_procedures(list(active_skills)),
        web_consent=web_consent,
        web_core=core,
        web_refusal=web_refusal if core else None,
    )


def _local_refusal(tools: Sequence[NeutralTool], mode: ChatMode | None, name: str) -> str | None:
    """Why the shell may not run this local tool at all this leg, or None.

    The mode first: a read-only mode also withholds the tool from the offer,
    and "/plan changes nothing" tells the model more than "not available"."""
    refused = mode_refusal(mode, name, tool_scopes=None)
    if refused is not None:
        return refused
    if name not in {t.name for t in tools}:
        return f"{name} is not available on this runtime"
    return None


def _taken_call_ids(transcript: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]) -> set[str]:
    """Every call id the run already used: in its transcript, and the ones
    an approval was claimed for."""
    taken = {
        str(call.get("id"))
        for message in transcript
        for call in message.get("tool_calls") or []
        if isinstance(call, dict) and call.get("id")
    }
    taken.update(
        str(c["call_id"])
        for c in ctx.get("consumed_tool_approvals") or []
        if isinstance(c, dict) and c.get("call_id")
    )
    return taken


async def _local_allowed(
    db: DbSession,
    run: m.AgentRun,
    tools: Sequence[NeutralTool],
    mode: ChatMode | None,
    *,
    calls: Sequence[ToolCall],
    harness: Harness,
    conn: m.McpConnection | None,
    pinned: Mapping[str, Any],
    active_skills: Sequence[LoadedSkill],
    ctx: dict[str, Any],
    guardrails: GuardrailContext,
) -> tuple[list[str], list[str]]:
    """Which local-execution calls the shell may run for this step: by tool
    name (what an older shell matches on) and by call id.

    The shell runs them BEFORE /tools decides, so this is /tools' verdict given
    up front, on the very calls the shell is handed:

    * offered this leg, and not withheld by the run's mode -- the frame has no
      say, neither tool belongs to a connection (see `authorize`);
    * and the B gate (`_b_gate`, the same computation /tools makes) allows
      the call -- or asks, and an operator approved that exact call. Since
      the call runs here, its approval is CLAIMED here, before it runs, one
      approval per call (`claim_approval`, recorded with the call id /tools
      then recognises): two identical calls on one approval let one run. A
      gate that denies, or asks without an approval left, keeps the call out:
      the shell posts it unexecuted and /tools refuses it or raises the
      approval before anything runs.

    A tool name is listed only when EVERY call of it in the step may run, so
    an older shell, which matches on names, never runs one that may not.
    `ctx`: the context this /step writes back whole, kept in step.

    A rehearsal (test run) gets no go-ahead at all: the shell then posts each
    local call unexecuted and /tools answers it with the simulated result.
    """
    if is_rehearsal(run):
        return [], []
    decisions = await live_decisions(db, context=ctx, tenant_id=run.tenant_id, task_id=run.task_id)
    names: list[str] = []
    ids: list[str] = []
    seen = [c.id for c in calls]
    repeated = {i for i in seen if seen.count(i) > 1}
    for name in _LOCAL_TOOLS:
        if _local_refusal(tools, mode, name) is not None:
            continue
        mine = [c for c in calls if c.name == name]
        if not mine:
            continue
        every = True
        for c in mine:
            if c.id in repeated:
                # Never a go-ahead for an id another call shares (fail closed).
                every = False
                continue
            sent = ToolCall(id=c.id, name=c.name, arguments=strip_justification(c.arguments)[0])
            verdict = _b_gate(
                harness,
                sent,
                advertised=c.name,
                renamed=False,
                conn=conn,
                pinned=pinned,
                active_skills=active_skills,
                schemas=ctx.get("tool_schemas", []),
                guardrails=guardrails,
            )
            if verdict.effect == "allow":
                ids.append(c.id)
                continue
            local = call_target(
                ctx, connection_id=None, core=True, tool=name, systems=(), core_names=()
            ).call(_call_sig(sent))
            if (
                verdict.effect == "ask"
                and decisions.get(local) == "approve"
                and await claim_approval(db, run, decisions, local, call_id=c.id, ctx=ctx)
                is not None
            ):
                ids.append(c.id)
                continue
            every = False
        if every:
            names.append(name)
    return names, ids


async def _answer_withheld_local_calls(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    calls: Sequence[ToolCall],
    tools: Sequence[NeutralTool],
    mode: ChatMode | None,
    transcript: list[dict[str, Any]],
) -> set[str]:
    """Refuse, here, every local call the shell may not run at all this leg.

    A shell runs run_shell/run_program before /tools can decide, and an older
    shell does not read `local_allowed`. So such a call is never handed to it:
    its refusal goes into the transcript as the call's result -- directly
    after the assistant message that asked for it -- and is audited as a
    denial, exactly as /tools would have. Returns the ids answered.
    """
    answered: set[str] = set()
    for call in calls:
        if call.name not in _LOCAL_TOOLS:
            continue
        reason = _local_refusal(tools, mode, call.name)
        if reason is None:
            continue
        transcript.append(
            _from_message(
                NeutralMessage(
                    role="tool",
                    content=f"ERROR: {reason}",
                    tool_call_id=call.id,
                    name=call.name,
                )
            )
        )
        await append_event(
            db,
            tenant_id=run.tenant_id,
            actor_type="agent",
            actor_id=agent.id,
            category="tool_action",
            action=f"tool.call:{call.name}",
            resource={
                "tool": call.name,
                "arguments": told_arguments(call.name, call.arguments, core=True, nobodys=False),
                **run_link(run.id, run.context),
            },
            decision="deny",
            reason=reason,
        )
        answered.add(call.id)
    return answered


def _route_of(ctx: Mapping[str, Any], advertised: str) -> tuple[str, str] | None:
    """The connection's and the tool's own name behind an advertised one, as
    the run was offered it; None for a tool no route names."""
    routes = ctx.get("tool_routes")
    pair = routes.get(advertised) if isinstance(routes, dict) else None
    if not isinstance(pair, list) or len(pair) != 2:
        return None
    return str(pair[0]), str(pair[1])


def _routed_connection(
    conns: list[m.McpConnection],
    ctx: dict[str, Any],
    advertised: str,
) -> tuple[m.McpConnection, str] | None:
    """The connection and real tool name for an advertised call, or None.

    `tool_routes` is written on the first /step when the department has more
    than one system. A missing table keeps the single-connection path.
    """
    route = _route_of(ctx, advertised)
    if route is None:
        return None
    conn = next((c for c in conns if c.name == route[0]), None)
    return (conn, route[1]) if conn is not None else None


@dataclass(frozen=True)
class _ConnectionLaunch:
    """One connection, ready to list: everything the database had to say
    about it (its login resolved into `env`) is in here, so listing it needs
    no session."""

    name: str
    connection_id: uuid.UUID
    transport: str
    cfg: dict[str, Any]
    #: What every `mcp_pool` entry point takes for this launch (`pool_launch`).
    pool: dict[str, Any]
    scopes: dict[str, Any] | None
    #: Whether its resources are listed: their names can be record names.
    lists_resources: bool = True


@dataclass(frozen=True)
class _PreparedTools:
    #: Each connection's outcome, in order: a launch to list, or the reason it
    #: offers nothing (None: absent without a word).
    entries: list[tuple[str, _ConnectionLaunch | None, str | None]]
    #: The agent's guardrail rules, which decide what is offered.
    guardrails: GuardrailContext
    #: connection name -> the configuration notice its login raised.
    notices: dict[str, dict[str, Any]]
    #: Filled while listing: by connection, what it has and the run is not offered.
    withheld: dict[str, list[str]] = field(default_factory=dict)


async def _resources_allowed(
    db: DbSession, run: m.AgentRun, conn: m.McpConnection, launch: McpLaunchEnv
) -> bool:
    """Whether the names of the connection's resources may reach whoever
    asked: as reading one (`control_tools._execute_read_resource`)."""
    if conn.transport == "manual_http":
        return False  # has none
    if waits_as_asked(run.context):
        return False  # the bridge may run on a login only the approved call has
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        return False
    check = await check_data(
        db,
        run=run,
        agent=agent,
        conn=conn,
        tool=READ_RESOURCE.name,
        arguments={},
        right="read",
    )
    return check.refusal is None and check.covers(launch.identity.login)


async def _prepare_connection_tools(
    db: DbSession,
    *,
    run: m.AgentRun,
    dept: m.Department | None,
    conns: list[m.McpConnection],
    pinned: Mapping[str, Any],
    guardrails: GuardrailContext | None = None,
) -> _PreparedTools:
    """Resolve every connection's login -- the only part of listing that
    touches the database -- one connection after another.

    Never beside another use of `db`: an AsyncSession refuses overlapping
    operations ("This session is provisioning a new connection; concurrent
    operations are not permitted"), and a connection whose login lost that
    race offered no tools to the run (live 2026-11-30, the mail assistant
    without its email tools). The slow part, starting each bridge and asking
    for its tools, is `_list_connection_tools`, which takes no session."""
    if guardrails is None:
        # The agent's rules decide what is offered (`_guardrails`); a caller
        # that holds them already passes them.
        agent = await db.get(m.Agent, run.agent_id)
        guardrails = await guardrail_runtime.request_guardrail_context(
            db,
            tenant_id=run.tenant_id,
            agent_id=run.agent_id,
            payload=pinned,
            frame=dept.frame if dept is not None else {},
            agent_threshold_eur=guardrail_runtime.threshold_of(
                agent.presentation if agent is not None else None
            ),
        )
    notices: dict[str, dict[str, Any]] = {}
    entries: list[tuple[str, _ConnectionLaunch | None, str | None]] = []
    for conn in conns:
        policy = guardrails.assigned.get(conn.name)
        if policy is None or not policy.enabled:
            # Nothing on it could be offered: the gate denies every tool of a
            # connection the frame does not grant or has switched off.
            entries.append((conn.name, None, None))
            continue
        cfg = _mcp_params(conn)
        try:
            launch = await _mcp_env(conn, db, run, listing=True)
            pool = pool_launch(conn, launch)
        except ConnectionRequired as exc:
            if not exc.is_notice:
                # No login at all: the tool is simply not there for this
                # run (only a call asks for a connection).
                entries.append((conn.name, None, None))
                continue
            # An incomplete or ambiguous login: told to the model in the
            # words a call would raise, and recorded as a notice.
            notices[conn.name] = exc.as_notice(conn.name)
            entries.append((conn.name, None, str(exc)))
            continue
        except Exception as exc:
            logger.warning(
                "connection %s (%s) offers no tools right now; the rest stay available",
                conn.name,
                conn.id,
                exc_info=True,
            )
            entries.append(
                (conn.name, None, " ".join(str(exc).split())[:200] or type(exc).__name__)
            )
            continue
        entries.append(
            (
                conn.name,
                _ConnectionLaunch(
                    name=conn.name,
                    connection_id=conn.id,
                    transport=conn.transport,
                    cfg=cfg,
                    pool=pool,
                    scopes=_manifest_scopes(conn),
                    lists_resources=await _resources_allowed(db, run, conn, launch),
                ),
                None,
            )
        )
    return _PreparedTools(entries=entries, guardrails=guardrails, notices=notices)


async def _list_connection_tools(
    prepared: _PreparedTools,
) -> tuple[
    list[dict[str, Any]],
    dict[str, list[str]],
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    """List every connected system's tools and the route each advertised name uses.

    One connection keeps today's list (every tool that server returns). Several
    connections are filtered by the department frame the same way the MCP
    gateway does, then merged. A name both systems offer is advertised as
    `<connection>.<tool>` so a call cannot land on the wrong one.

    A connection that fails to list is not dropped silently: the caller tells
    the model, and the other connections stay in the list.

    Takes no database session: it runs beside the preamble, which uses the
    run's (see `_prepare_connection_tools`)."""
    guardrails = prepared.guardrails

    async def _one(
        name: str, launch: _ConnectionLaunch | None, refused: str | None
    ) -> tuple[str, list[Any], str | None, list[dict[str, str]], list[str]]:
        if launch is None:
            return name, [], refused, [], []
        cfg = launch.cfg
        try:
            listed = await mcp_pool.tools(launch.connection_id, **launch.pool)
            if launch.transport == "manual_http":
                listed_resources, listed_prompts = [], []
            else:
                listed_resources = (
                    await mcp_pool.resources(launch.connection_id, **launch.pool)
                    if launch.lists_resources
                    else []
                )
                listed_prompts = await mcp_pool.prompt_names(launch.connection_id, **launch.pool)
        except Exception as exc:
            logger.warning(
                "connection %s (%s) offers no tools right now; the rest stay available",
                name,
                launch.connection_id,
                exc_info=True,
            )
            reason = " ".join(str(exc).split())[:200] or type(exc).__name__
            return name, [], reason, [], []
        # Offered only what the gate would let through -- with one connection
        # too. That case used to keep the server's whole list, so a frame's
        # `only` withheld mail_* at call time while the model was still offered
        # every one of them (live 2026-11-13).
        noted = [
            t
            for t in apply_tool_notes(listed, cfg)
            if guardrail_runtime.offers_listed(
                guardrails,
                connection=name,
                tool=t.name,
                scopes=launch.scopes,
                config=cfg,
                annotations=t.annotations,
            )
        ]
        offered = {t.name for t in noted}
        prepared.withheld[name] = [t.name for t in listed if t.name not in offered]
        return name, noted, None, listed_resources, listed_prompts

    found = await asyncio.gather(*(_one(*entry) for entry in prepared.entries))
    discovered: dict[str, list[Any]] = {}
    unavailable: list[dict[str, str]] = []
    resources: list[dict[str, str]] = []
    prompts: list[dict[str, str]] = []
    for name, tools, reason, listed_resources, listed_prompts in found:
        discovered[name] = tools
        if reason:
            item: dict[str, Any] = {"name": name, "reason": reason}
            if name in prepared.notices:
                item["notice"] = prepared.notices[name]
            unavailable.append(item)
        for item in listed_resources:
            resources.append({**item, "connection": name})
        for prompt_name in listed_prompts:
            prompts.append({"connection": name, "name": prompt_name})
    routes = build_routes(
        {name: [t.name for t in tools] for name, tools in discovered.items()},
        reserved=CONTROL_TOOL_NAMES,
    )
    by_real = {(route.connection, route.tool): advertised for advertised, route in routes.items()}
    schemas: list[dict[str, Any]] = []
    for conn_name, tools in discovered.items():
        for tool in tools:
            schema: dict[str, Any] = {
                "name": by_real[(conn_name, tool.name)],
                "description": tool.description,
                "parameters": tool.parameters,
                "annotations": tool.annotations,
            }
            file_arguments = getattr(tool, "file_arguments", ())
            if file_arguments:
                # For the container's shell (`StepResult.tool_calls`), never
                # for the model: `mcp_tools` below takes the named keys only.
                schema["file_arguments"] = [list(path) for path in file_arguments]
            schemas.append(schema)
    route_map = {name: [route.connection, route.tool] for name, route in routes.items()}
    return schemas, route_map, unavailable, resources, prompts


async def _discover_connection_tools(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conns: list[m.McpConnection],
    pinned: Mapping[str, Any],
) -> tuple[
    list[dict[str, Any]],
    dict[str, list[str]],
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    """Both halves in a row, for a caller with nothing to overlap."""
    del agent  # the run decides whose login (connections/access.py)
    prepared = await _prepare_connection_tools(db, run=run, dept=dept, conns=conns, pinned=pinned)
    return await _list_connection_tools(prepared)


def _manifest_scopes(conn: m.McpConnection | None) -> dict[str, Any] | None:
    """The read/write/send classification `required_right` needs, resolved
    from `conn`'s plugin manifest -- NOT `conn.scopes` itself, which is an
    unrelated, list-shaped DB column that happens to share the name (see
    `resolve_tool_pack_connection`'s docstring). Falls back to `conn.scopes`
    only for a connection with no matching manifest that still carries an
    operator-supplied dict there directly.
    """
    if conn is None:
        return None
    cfg = _mcp_params(conn)
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is not None and isinstance(manifest_conn.scopes, dict):
        return manifest_conn.scopes
    return conn.scopes if isinstance(conn.scopes, dict) else None


def _manifest_guardrail_attributes(
    conn: m.McpConnection | None,
) -> list[dict[str, Any]]:
    if conn is None:
        return []
    cfg = _mcp_params(conn)
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is None:
        return []
    return [
        {
            "key": attribute.key,
            "datatype": attribute.datatype,
            "tools": attribute.tools,
            "extract": attribute.extract,
        }
        for attribute in manifest_conn.guardrail_attributes
    ]


async def _link_ctx_for(
    conn: m.McpConnection | None, db: DbSession, run: m.AgentRun, ctx: dict[str, Any]
) -> LinkContext | None:
    """The connection's capa link declaration plus its RESOLVED env: a personal
    login's base URL lives there, not in the config. None when nothing is
    declared or the env cannot be had -- links are cosmetic and must never
    fail a call that already succeeded."""
    # Declared at all? Resolving the env can mint a token; a connection whose
    # capa declares no links must not pay for that on every call.
    declared = link_context(conn)
    if conn is None or declared is None:
        return None
    try:
        # `ctx` is written back whole after this call: a cleared call to
        # action must be cleared in it too.
        env = (await _mcp_env(conn, db, run, ctx=ctx)).env
    except ConnectionRequired:
        return None
    except Exception:
        logger.warning("record link env for %s could not be resolved", conn.name, exc_info=True)
        return None
    return replace(declared, env=env)


async def _mcp_env(
    conn: m.McpConnection,
    db: DbSession,
    run: m.AgentRun,
    *,
    tool: str | None = None,
    listing: bool = False,
    ctx: dict[str, Any] | None = None,
    asked: bool = False,
) -> McpLaunchEnv:
    # The run decides whose account the bridge gets (connections/access.py).
    # A rehearsal asks nobody to connect an account: the call is simulated.
    # `asked`: the call `runs_as_asked`; its tool must be listed for it, too.
    with as_asked(run, asked or (listing and waits_as_asked(run.context))):
        return await run_mcp_env(
            db,
            run=run,
            conn=conn,
            tool=tool,
            listing=listing,
            ctx=ctx,
            record=not is_rehearsal(run),
        )


# --------------------------------------------------------------------- step


def _active_skills_of(ctx: Mapping[str, Any], assigned: Sequence[LoadedSkill]) -> list[LoadedSkill]:
    """The run's active skills, as every /step and /tools reads them."""
    active_ids = {str(s) for s in ctx.get("active_skill_ids", [])}
    return [s for s in assigned if str(s.skill_version_id) in active_ids]


def _skill_snapshot(active_skills: Sequence[LoadedSkill]) -> dict[str, Any]:
    """The active skills' guardrails, stored with a held call: the re-run is
    decided with the thresholds in force when the call was made, whatever is
    active on the leg that resumes it."""
    return {
        "skill_guards": [
            {"gt": g.gt, "metric": g.metric}
            for s in active_skills
            for g in s.definition.guardrails
            if g.type == "value_threshold" and g.then == "require_approval"
        ],
        "skill_tool_names": sorted(s.tool_name for s in active_skills),
    }


def _skill_guard(
    active_skills: Sequence[LoadedSkill],
    value_spec: dict[str, Any] | None,
    stored: Mapping[str, Any] | None = None,
) -> tuple[tuple[float | None, ...], dict[str, Any] | None]:
    """The active skills' value thresholds, and the value spec that measures them.

    A skill's value_threshold guardrail names both its threshold and the
    argument it measures (`metric`); that key is the skill's config, so it is
    merged into the connection's value spec here -- the same merge the
    in-process engine makes -- or the threshold could never see a value.
    """
    guards: list[tuple[float | None, str | None]] = [
        (g.gt, g.metric)
        for s in active_skills
        for g in s.definition.guardrails
        if g.type == "value_threshold" and g.then == "require_approval"
    ]
    # `stored` (a held call's `_skill_snapshot`) adds the guardrails in force
    # when the call was made.
    for raw in (stored or {}).get("skill_guards") or []:
        if isinstance(raw, dict):
            gt = raw.get("gt")
            guards.append(
                (
                    float(gt) if isinstance(gt, (int, float)) else None,
                    str(raw["metric"]) if raw.get("metric") else None,
                )
            )
    metrics = [metric for _gt, metric in guards if metric]
    spec = value_spec
    if metrics:
        spec = dict(value_spec or {})
        spec["direct_fields"] = [*(spec.get("direct_fields") or []), *metrics]
    return tuple(gt for gt, _metric in guards), spec


async def _record_values(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection | None,
    ctx: Mapping[str, Any],
    tool: str,
    arguments: dict[str, Any],
    tier: RiskTier,
    value_spec: dict[str, Any] | None,
    guardrails: GuardrailContext,
    data_check: DataCheck,
    asked: bool = False,
) -> Mapping[tuple[str, str], FieldValue]:
    """What the agent's rules compare of the record a connection call acts
    on, read before it is decided (`mcp_gateway.pool_record_values`): a read
    tool's annotations as /tools listed it (`ctx["tool_schemas"]`, under the
    name it was advertised as), the connection's attribute specs and the
    call's own `value_spec`, so a read is gated as the call is."""
    from oc8.api.mcp_gateway import advertised_as, pool_record_values

    if conn is None:
        return NO_RECORD_VALUES
    schemas = ctx.get("tool_schemas", [])

    def _annotations(read_tool: str) -> Mapping[str, Any] | None:
        entry = _listed_schema(schemas, advertised_as(ctx, conn.name, read_tool))
        notes = entry.get("annotations") if entry is not None else None
        return notes if isinstance(notes, dict) else None

    return await pool_record_values(
        db,
        run=run,
        agent=agent,
        conn=conn,
        guardrails=guardrails,
        tool=tool,
        arguments=arguments,
        tier=tier,
        value_spec=value_spec,
        attribute_specs=_manifest_guardrail_attributes(conn),
        annotations_of=_annotations,
        data_check=data_check,
        asked=asked,
    )


@dataclass(frozen=True)
class HeldGuard:
    """How a held call's re-run is tiered and valued: worked out once
    (`_held_guard`) for both its lookup (`_record_values`) and its verdict
    (`_held_call_verdict`), so both judge the same call."""

    tier: RiskTier
    thresholds: tuple[float | None, ...]
    value_spec: dict[str, Any] | None


def _held_guard(
    conn: m.McpConnection,
    ctx: Mapping[str, Any],
    tool: str,
    advertised: str,
    arguments: dict[str, Any],
    active_skills: Sequence[LoadedSkill],
    *,
    stored: Mapping[str, Any] | None = None,
) -> HeldGuard:
    """A held call's tier (with the annotations /tools saw under
    `advertised`), and the active skills' thresholds and value spec, those in
    force when it was made (`stored`) included."""
    cfg = _mcp_params(conn)
    thresholds, value_spec = _skill_guard(
        active_skills,
        cfg.get("value_spec") if isinstance(cfg.get("value_spec"), dict) else None,
        stored,
    )
    held = ToolCall(id="held", name=tool, arguments=arguments)
    tier = _call_tier(
        held, advertised=advertised, renamed=True, conn=conn, schemas=ctx.get("tool_schemas", [])
    )
    return HeldGuard(tier=tier, thresholds=thresholds, value_spec=value_spec)


def _held_call_verdict(
    *,
    agent: m.Agent,
    dept: m.Department | None,
    conn: m.McpConnection,
    pinned: Mapping[str, Any],
    ctx: Mapping[str, Any],
    tool: str,
    advertised: str,
    arguments: dict[str, Any],
    active_skills: Sequence[LoadedSkill],
    guardrails: GuardrailContext,
    guard: HeldGuard,
    held_call: HeldCall,
    stored: Mapping[str, Any] | None = None,
    decisions: Decisions | None = None,
    record_values: Mapping[tuple[str, str], FieldValue] = NO_RECORD_VALUES,
    data_refusal: str | None = None,
) -> tuple[str, str, bool, dict[str, Any]]:
    """What happens to a held connection call now: ("run" | "refuse" | "park",
    why, whether it runs on an approval, the card's terms). A call that runs
    on one has it claimed by the caller BEFORE it runs, and parks when none is
    left -- `why` is then the reason to ask again.

    The card's terms are what a parked call's card stores as the other
    runtimes do (`_park_held_call`): its tier, its connection and why it is
    held (`card_rule.card_guardrail`). Given when the call parks and when it
    runs on an approval, since the caller parks it after all when a racing
    request used that approval; the caller uses them only when it parks.
    Empty otherwise.

    An answered elicitation re-runs the call on a later /step. It runs NOW, so
    it is decided now, as /tools would decide it, on exactly the `arguments`
    that will be sent (the answer merged in): the PEP -- frame, narrowing, the
    active skills' thresholds and the run's mode as they are at this moment --
    then the B gate, tiered with the annotations /tools saw under `advertised`.

    Either one holding it for a human parks it for an approval of THIS call. An
    approval of the call as it was before the answer covers it only when the
    answer left the arguments unchanged -- the signatures then match.

    `guard`: the call's tier, thresholds and value spec (`_held_guard`), as
    its lookup used them. `record_values`: the lookups made for exactly these
    arguments (`_record_values`); without them every record field is doubt.
    `data_refusal`: why the call may not reach whoever asked (`check_data`).
    `held_call`: the call as decisions name it, its connection included.
    """
    frame = dept.frame if dept is not None else {}
    narrowing = pinned["narrowing"] or {}
    held = ToolCall(id="held", name=tool, arguments=arguments)
    schemas = ctx.get("tool_schemas", [])
    decision = _authorize(
        agent,
        held,
        frame=frame,
        guardrails=guardrails,
        tier=guard.tier,
        input_schema=_input_schema(schemas, advertised),
        connection_key=conn.name,
        tool_scopes=_manifest_scopes(conn),
        skill_tool_names=frozenset(s.tool_name for s in active_skills)
        | frozenset(str(n) for n in (stored or {}).get("skill_tool_names") or []),
        skill_thresholds=guard.thresholds,
        value_spec=guard.value_spec,
        guardrail_attribute_specs=_manifest_guardrail_attributes(conn),
        recipient_fields=_declared_recipient_fields(conn.config if conn is not None else None),
        narrowing=narrowing,
        is_team_lead=bool(pinned["is_team_lead"]),
        chat_mode=mode_from_context(ctx),
        # Always the connection's tool, whatever core tool shares its name.
        routed=True,
        record_values=record_values,
        config=_mcp_params(conn),
    )
    held_decisions = decisions if decisions is not None else Decisions(ctx)
    verdict = held_decisions.get(held_call)
    if decision.effect is not Effect.DENY and data_refusal is not None:
        decision = Decision(Effect.DENY, data_refusal)
    if decision.effect is Effect.DENY:
        decision = told_why(decision, held_decisions, held_call)
        return "refuse", decision.reason or "denied", False, {}
    if verdict == "reject":
        return "refuse", rejection_text(held_decisions.entry(held_call)), False, {}
    # The gate before the park: its refusals (read-before-write, a
    # procedure) come first, as in /tools.
    gate = _b_gate(
        Harness.from_run_context(dict(ctx)),
        held,
        advertised=advertised,
        renamed=True,
        conn=conn,
        pinned=pinned,
        active_skills=active_skills,
        schemas=schemas,
        guardrails=guardrails,
        rules_decided=guardrail_runtime.rules_decided(decision),
    )
    if gate.effect == "deny":
        return "refuse", gate.reason or "denied", False, {}
    held_by = card_guardrail(decision.context, connection=conn.name, tool=tool, gate=gate)
    card: dict[str, Any] = {
        "risk_tier": card_tier(
            guard.tier, tool, arguments, scopes=_manifest_scopes(conn), config=_mcp_params(conn)
        ),
        "connection_id": str(conn.id),
        **({"guardrail": held_by} if held_by is not None else {}),
    }
    if decision.effect is Effect.REQUIRE_APPROVAL and verdict != "approve":
        return "park", decision.reason or "", False, card
    if gate.effect == "ask" and verdict != "approve":
        return "park", gate.preview or "", False, card
    if decision.effect is Effect.REQUIRE_APPROVAL or gate.effect == "ask":
        return "run", decision.reason or gate.preview or "", True, card
    return "run", "", False, {}


async def _park_held_call(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    ctx: dict[str, Any],
    pending: Mapping[str, Any],
    tool: str,
    arguments: dict[str, Any],
    reason: str,
    card: Mapping[str, Any] = MappingProxyType({}),
) -> None:
    """Hold the answered call for a human, exactly as /tools holds a new write:
    an approval of the MERGED call, and the run parked on it. The pending entry
    keeps the merged arguments, so the approved call is the one that runs.
    `card`: the card's tier, connection and why it is held, as
    `_held_call_verdict` worked them out."""
    file_terms = await held_file_terms(
        db, files=RunFiles.of(run), arguments=arguments, paths=_call_file_paths(ctx, tool) or []
    )
    ar = await raise_approval(
        db,
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        task_id=run.task_id,
        action_type="tool_send",
        title=f"{agent.name} wants to call {tool}",
        detail=reason,
        payload={
            "tool": tool,
            "arguments": arguments,
            "justification": "",
            "preview": reason,
            "run_id": str(run.id),
            **card,
            **file_terms,
        },
    )
    ctx["pending_elicitation"] = {**pending, "arguments": arguments, "merged": True}
    ctx["isolated_result"] = {"status": "waiting_for_approval", "output": reason}
    run.context = ctx
    await publish_created(db, ar)


async def _finish_elicitation(
    db: DbSession,
    run: m.AgentRun,
    dept: m.Department | None,
    ctx: dict[str, Any],
    transcript: list[dict[str, Any]],
    *,
    agent: m.Agent,
    pinned: Mapping[str, Any],
    active_skills: Sequence[LoadedSkill],
    placement: _Placement | None = None,
    placed: list[WorkspaceFile] | None = None,
) -> tuple[str, str] | None:
    """Send the operator's answer back to the server and finish the same call.

    A file the finished call fetched is appended to `placed` (for the shell
    to write into /workspace/input) when `placement` says where; the model
    reads its path, or only its file id when there is no `placement`.

    Returns `(status, text)` when this /step has to end suspended instead:
    ("waiting_for_approval", reason) when the answered call is parked for an
    approval (`_held_call_verdict`), ("waiting_for_input", question) when the
    server asks again.
    """
    pending = ctx.get("pending_elicitation")
    if not isinstance(pending, dict):
        return None
    answers = [
        item
        for item in ctx.get("clarifications", [])
        if isinstance(item, dict) and item.get("answer")
    ]
    if not answers:
        return None
    from oc8.api.mcp_gateway import _connections

    tool = str(pending.get("tool") or "")
    connection_name = str(pending.get("connection") or "")
    advertised = str(pending.get("advertised") or tool)
    # Already merged when it was parked for an approval of the merged call:
    # merging the answer again would change nothing a JSON answer set, but an
    # approval is matched on the exact arguments, so never touch them twice.
    arguments = (
        dict(pending.get("arguments") or {})
        if pending.get("merged")
        else arguments_with_answer(dict(pending.get("arguments") or {}), str(answers[-1]["answer"]))
    )
    systems = await _connections(db, run, dept)
    conn = next((item for item in systems if item.name == connection_name), None)
    # An approval covers one run of the call it approved, claimed before it
    # runs (`claim_approval`).
    decisions = await live_decisions(
        db, context=dict(ctx), tenant_id=run.tenant_id, task_id=run.task_id
    )
    # The answered call is decided with its files pinned and checked, as
    # /tools decides a new one: an entry parked before file references (or an
    # answer that names a file) may name one by its name only, and an approval
    # stands for a file id -- never for whatever carries that name now.
    file_refusal: str | None = None
    if conn is not None and tool:
        await _know_file_arguments(
            db, run=run, dept=dept, pinned=pinned, conn=conn, ctx=ctx, advertised=advertised
        )
        arguments, file_refusal = await _pin_call_files(
            db, run, ctx, advertised, arguments, strict=True, connection=conn.name
        )
    held_call = call_target(
        ctx,
        connection_id=conn.id if conn is not None else None,
        core=False,
        tool=tool,
        systems=[item.name for item in systems],
        core_names=CONTROL_TOOL_NAMES,
    ).call(_call_sig(ToolCall(id="held", name=tool, arguments=arguments)))
    guardrails = await _guardrails(db, agent=agent, pinned=pinned, dept=dept)
    held_guard = (
        _held_guard(conn, ctx, tool, advertised, arguments, active_skills, stored=pending)
        if conn is not None and tool and file_refusal is None
        else None
    )
    # As in /tools: a release withdrawn while the call was held refuses it.
    held_asked = runs_as_asked(decisions, held_call)
    with as_asked(run, held_asked):
        held_check = (
            await check_data(db, run=run, agent=agent, conn=conn, tool=tool, arguments=arguments)
            if conn is not None and held_guard is not None
            else DataCheck()
        )
    # The record the rules compare, read on the arguments decided below.
    held_records = (
        await _record_values(
            db,
            run=run,
            agent=agent,
            conn=conn,
            ctx=ctx,
            tool=tool,
            arguments=arguments,
            tier=held_guard.tier,
            value_spec=held_guard.value_spec,
            guardrails=guardrails,
            data_check=held_check,
            asked=held_asked,
        )
        if held_guard is not None
        else NO_RECORD_VALUES
    )
    effect, why, on_approval, held_card = (
        _held_call_verdict(
            agent=agent,
            dept=dept,
            conn=conn,
            pinned=pinned,
            ctx=ctx,
            tool=tool,
            advertised=advertised,
            # The arguments that will actually be sent, answer included.
            arguments=arguments,
            active_skills=active_skills,
            guardrails=guardrails,
            guard=held_guard,
            held_call=held_call,
            stored=pending,
            decisions=decisions,
            record_values=held_records,
            data_refusal=held_check.refusal,
        )
        if conn is not None and held_guard is not None
        else ("refuse", file_refusal or "", False, {})
    )
    if conn is not None and (effect != "refuse" or why == held_check.refusal):
        # The areas noted, or the way to connect a login shown.
        applied = await apply_check(
            db, run=run, conn=conn, decision=Decision(Effect.ALLOW), check=held_check, ctx=ctx
        )
        if applied.effect is Effect.DENY:
            effect, why, on_approval, held_card = "refuse", applied.reason, False, {}
        await store_notes(db, run)
    if (effect == "park" or on_approval) and (
        unknown := _unknown_files_refusal(ctx, advertised, conn)
    ):
        effect, why, on_approval, held_card = "refuse", unknown, False, {}
    # A rehearsal never parks a call; should one reach here anyway, it is not
    # run (as the in-process engine's held-call resume).
    held_sim = (
        human_wait("approval")
        if is_rehearsal(run) and conn is not None and tool and effect != "refuse"
        else None
    )
    # Run as it was asked, it uses up that approval, needed or not.
    # Likewise once the rules let it through: somebody said yes to this very call.
    held_yes: str | None = None
    if (
        effect == "run"
        and (on_approval or held_asked or decisions.available(held_call))
        and held_sim is None
    ):
        held_yes = await claim_approval(db, run, decisions, held_call, ctx=ctx)
        if held_yes is None and (on_approval or held_asked):
            # A racing request used the approval: a person is asked again.
            effect = "park"
        else:
            why = ""
    #: Set when the call was approved for a system renamed or removed since.
    changed: str | None = None
    if conn is None or effect == "refuse":
        refused = Decision(Effect.DENY, why)
        told = await told_of_changed_system(
            db, run=run, decisions=decisions, call=held_call, decision=refused, ctx=ctx
        )
        if told is not refused:
            why = changed = told.reason
    if conn is not None and tool:
        # Audited like any call: the held re-run is a new one.
        await append_event(
            db,
            tenant_id=run.tenant_id,
            actor_type="agent",
            actor_id=agent.id,
            category="tool_action",
            action=f"tool.call:{tool}",
            resource={"tool": tool, "arguments": arguments, **run_link(run.id, run.context)},
            decision={"run": "allow", "refuse": "deny", "park": "require_approval"}[effect],
            reason=why or None,
            originating_operator=ctx.get("originating_operator"),
        )
    if conn is not None and tool and effect == "park" and held_sim is None:
        await _park_held_call(
            db,
            run=run,
            agent=agent,
            ctx=ctx,
            pending=pending,
            tool=tool,
            arguments=arguments,
            reason=why,
            card=held_card,
        )
        return "waiting_for_approval", why
    refusal = why if effect == "refuse" else None
    dispatched = False
    #: No longer to be made: what the call claimed before it asked goes back.
    created_nothing = True
    #: Answered by the tool or by a replay: only then is there a result to
    #: audit. A usage refusal never reached the tool.
    ran = False
    held_started_at = dt.datetime.now(dt.UTC)
    #: The files the held call's result kept (oc8.agent.run_files).
    held_kept: list[KeptFile] = []
    overview: str | None = None
    cite: str | None = None
    if changed is not None:
        output = f"ERROR: {changed}"
    elif conn is None or not tool:
        output = "ERROR: the connection that asked for this answer is no longer available"
    elif refusal is not None:
        output = f"ERROR: {refusal}"
    elif held_sim is not None:
        output = held_sim.output
    else:
        # The same replay-safety as /tools (B9), keyed on the merged call: an
        # identical later call -- which the run-long approval would also let
        # through -- gets this result back instead of acting twice, and so
        # does a re-run after a crash before this request committed.
        held_tc = ToolCall(id="held", name=tool, arguments=arguments)
        held_writes = required_right(tool, _manifest_scopes(conn)) != "read"
        schema = next(
            (
                raw
                for raw in ctx.get("tool_schemas", []) or []
                if isinstance(raw, dict) and raw.get("name") == advertised
            ),
            None,
        )
        notes = schema.get("annotations") if schema is not None else None
        held_idempotent = isinstance(notes, dict) and notes.get("idempotentHint") is True
        held_reader = (
            await stored_reader(db, held_check, run=run, agent=agent, conn=conn, tool=tool)
            if held_writes
            else Reader()
        )
        #: The login the call ran on, or would have if this is its earlier result.
        held_login = held_reader.account
        replayed = await replay_for(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            tc=held_tc,
            connection_id=conn.id,
            # Without a login nothing was judged: no earlier answer either.
            writes=held_writes and held_check.may_answer,
            reader=held_reader,
            idempotent=held_idempotent,
            approval=held_yes,
        )
        held_hold = (
            await reserve_usage(
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                tool_key=conn.name,
                limits=guardrail_runtime.usage_limits(
                    guardrails,
                    connection=conn.name,
                    tool=tool,
                    tier=_call_tier(
                        held_tc,
                        advertised=advertised,
                        renamed=True,
                        conn=conn,
                        schemas=ctx.get("tool_schemas", []),
                    ),
                    right=required_right(tool, _manifest_scopes(conn)),
                    config=_mcp_params(conn),
                    arguments=arguments,
                ),
            )
            if replayed is None
            else None
        )
        if replayed is not None:
            ran = True
            created_nothing = False
            output = replayed
        elif held_hold is not None and held_hold.refusal is not None:
            await record_limit_refusal(
                db,
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                tool=tool,
                arguments=arguments,
                refusal=held_hold.refusal,
                link=run_link(run.id, run.context),
                originating_operator=ctx.get("originating_operator"),
            )
            output = held_hold.refusal
        else:
            dispatched = True
            ran = True
            # Whether the call reached the tool: only one that never did (its
            # environment or session could not be set up) gives its count back.
            held_reached = False
            held_login = None
            created_nothing = False
            try:
                # `ctx` is written back whole below: the call to action goes in too.
                launch = await _mcp_env(conn, db, run, tool=tool, ctx=ctx, asked=held_asked)
                if not held_check.covers(launch.identity.login):
                    raise PermissionError(no_access_text(conn, held_check.asker))
                pool = pool_launch(conn, launch)
                held_login = login_key(conn, launch.identity.login)
                held_reached = True
                with collect_kept_files() as held_kept:
                    output = await mcp_pool.call(
                        conn.id,
                        tool=tool,
                        arguments=arguments,
                        files=RunFiles.of(run),
                        # Only a read is sent again when throttled.
                        read=mcp_pool.counts_as_read(
                            account_right=launch.right,
                            call_right=required_right(tool, _manifest_scopes(conn)),
                            annotations=notes if isinstance(notes, dict) else None,
                            classified=classifies(tool, _manifest_scopes(conn)),
                        ),
                        system=conn.name,
                        **pool,
                    )
                await record_for(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    tc=held_tc,
                    connection_id=conn.id,
                    writes=held_writes,
                    output=output,
                    idempotent=held_idempotent,
                    account=held_login,
                    approval=held_yes,
                )
            except ElicitationNeeded as exc:
                # Asked again: suspend for the operator, as the engine does and
                # as /tools does on a first question -- not on to the model.
                if held_hold is not None:
                    await held_hold.settle(succeeded=False)
                ctx["pending_elicitation"] = {
                    "connection": connection_name,
                    "tool": tool,
                    "advertised": advertised,
                    "arguments": arguments,
                    "question": exc.message,
                    "claimed": pending.get("claimed") or [],
                    "skill_guards": pending.get("skill_guards") or [],
                    "skill_tool_names": pending.get("skill_tool_names") or [],
                }
                transcript.append(
                    _from_message(
                        NeutralMessage(
                            role="user",
                            content=f"The same call {tool} still needs an answer:\n{exc.message}",
                        )
                    )
                )
                ctx["transcript"] = transcript
                ctx["isolated_result"] = {"status": "waiting_for_input", "output": exc.message}
                run.context = ctx
                return "waiting_for_input", exc.message
            except Exception as exc:
                output = f"ERROR: {exc}"
                created_nothing = not held_reached or changed_nothing(exc)
                held_reached = held_reached and not never_reached_the_tool(exc)
            if held_hold is not None:
                # Reached the tool: counts, even if it failed.
                await held_hold.settle(succeeded=held_reached)
            await touches.note_touch(
                db,
                run=run,
                conn=conn,
                login=held_login,
                tool=tool,
                arguments=arguments,
                result=output,
            )
        if not output.startswith("ERROR:"):
            overview = await overview_for(
                db,
                run=run,
                agent=agent,
                conn=conn,
                login=held_login,
                tool=tool,
                arguments=arguments,
                result=output,
                ctx=ctx,
            )
            # Linked like any tool result (the replay record above stays raw),
            # so the answered call's records carry oc8_url too.
            output, issued = await enrich_and_remember(
                db,
                tenant_id=run.tenant_id,
                scope=await link_scope(db, run=run),
                ctx=await _link_ctx_for(conn, db, run, ctx),
                tool_name=tool,
                arguments=arguments,
                output=output,
            )
            output, cite = await number_records(
                db,
                run=run,
                conn=conn,
                login=held_login,
                check=held_check,
                tool=tool,
                arguments=arguments,
                output=output,
                issued=issued,
                ctx=ctx,
            )
            if issued and held_writes:
                await note_approved_result(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    tool_names=(advertised, tool),
                    arguments=arguments,
                    urls=issued,
                )
    if (
        held_kept
        and placement is not None
        and placed is not None
        and not output.startswith("ERROR:")
    ):
        # Handed back with this /step: the shell writes it before it runs
        # anything the model asks for next.
        files, lines = _workspace_files(held_kept, placement)
        placed.extend(files)
        output = "\n".join(lines) + "\n" + output
    if created_nothing:
        await give_back_created(
            db, tenant_id=run.tenant_id, run_id=run.id, taken=pending_claims(pending)
        )
    ctx.pop("pending_elicitation", None)
    transcript.append(
        _from_message(
            NeutralMessage(
                role="user",
                content=(
                    f"The same call {tool} finished with the operator's answer:\n"
                    f"{with_overview(output, cite, overview)}"
                ),
            )
        )
    )
    # The held re-run in the run's timeline, like any call. Into `ctx` -- which
    # /step writes back whole -- not appended in SQL, which that write-back
    # would overwrite.
    held_entry: dict[str, Any] = {
        "tool": tool,
        "arguments": arguments,
        "result": output[:300],
        "step": int(ctx.get("steps", 0)),
        "connection": connection_name or None,
        "state": call_state_for(output, dispatched=dispatched),
    }
    if dispatched and created_nothing:
        held_entry[CHANGED_NOTHING_KEY] = True
    if held_sim is not None:
        held_entry = mark_simulated({**held_entry, "state": "done"}, held_sim)
    ctx["toolCalls"] = [*(ctx.get("toolCalls") or []), held_entry]
    if ran:
        # With the timeline entry, in this /step's transaction.
        await audit_tool_result(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            tool=tool,
            link=run_link(run.id, run.context),
            connection=connection_name or None,
            ok=not output.startswith("ERROR:"),
            duration_ms=int((dt.datetime.now(dt.UTC) - held_started_at).total_seconds() * 1000),
            originating_operator=ctx.get("originating_operator"),
        )
    ctx["transcript"] = transcript
    run.context = ctx
    return None


class WorkspaceFile(BaseModel):
    """A file a tool result kept, for the shell to write into the run's
    workspace. The bytes travel here, beside the result -- never in `output`,
    which the model reads."""

    path: str  # /workspace/input/<safe, unique name>
    file_id: str
    content_b64: str
    size: int
    mime_type: str


#: The most names of /workspace/input a shell's listing is read for.
_MAX_INPUT_NAMES = 10_000


@dataclass
class _Placement:
    """Where one response's fetched files go: the names /workspace/input
    already has (the shell's listing, and those handed out so far) and the
    bytes still left to hand out (`run_tool_files_max_bytes`)."""

    taken: set[str]
    budget: int

    @classmethod
    def of(cls, listing: list[str] | None) -> _Placement | None:
        """None for a caller that sent no listing: it writes no files."""
        if listing is None:
            return None
        return cls(
            taken={str(name) for name in listing[:_MAX_INPUT_NAMES]},
            budget=get_settings().run_tool_files_max_bytes,
        )


class StepBody(BaseModel):
    #: As `ToolsBody.workspace_input`: the shell's listing of the run's
    #: /workspace/input, so a held call this /step finishes can hand back the
    #: file it fetched (`StepResult.files`). An older shell posts no body.
    workspace_input: list[str] | None = None


class StepResult(BaseModel):
    done: bool
    text: str = ""
    tool_calls: list[dict[str, Any]] = []
    #: Set only when the model was truncated by its token budget without
    #: producing an answer or a tool call, even after a retry with a bumped
    #: budget (see engine.py's identical check) -- the shell must report this
    #: verbatim as the run's terminal status instead of its own done/no-calls
    #: heuristic, which would otherwise read a truncation as "the agent
    #: finished".
    status_override: str | None = None
    #: True when this agent's resolved caps say the model can cope with
    #: concurrent tool results in one turn (spec §3.5) -- see each
    #: `tool_calls` entry's own `"tier"` key for which calls that covers.
    #: A hint only: the shell decides whether/how to batch, and /tool's own
    #: authorization below runs unconditionally for every call either way.
    parallel_tool_calls: bool = False
    #: Generated `oc8_tools.py` source for code-mode runs (ruling 6). Empty
    #: when code_mode is off or the seed has not stored it. The shell writes
    #: the file once when present and missing on disk.
    sdk_py: str = ""
    #: The local-execution tools (run_shell, run_program) the shell may run
    #: in its container for THIS step's calls. The shell executes them BEFORE
    #: posting to /tools, so /tools' PEP decision comes too late to stop the
    #: command itself -- this is the PEP's answer given up front: offered this
    #: leg, and not withheld by the turn's mode. Absent (an older backend) or
    #: not naming the tool means "do not run it"; the shell then posts the call
    #: without a result and gets the "was not executed locally" refusal.
    local_allowed: list[str] = []
    #: The same go-ahead per call id, for a shell that reads it: a step with
    #: two identical calls and one approval lets exactly one of them run,
    #: where the name list above can only allow both or neither.
    local_allowed_calls: list[str] = []
    #: The called tools this run was offered, each with the arguments its schema
    #: declares: the names the shell may write into its log. Any other name is the
    #: model's own words.
    declared: dict[str, list[str]] = {}
    #: The files a held call this /step finished fetched, for the shell to
    #: write into /workspace/input before it runs anything else.
    files: list[WorkspaceFile] = []


@router.post(
    "/internal/agent/{run_id}/step",
    response_model=StepResult,
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def step(
    run_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    body: StepBody | None = None,
) -> StepResult:
    run = await _isolated_run_for_token(run_id, db, principal)
    if run.phase in START_PHASES:
        # The shell is up and asking: the workspace has started.
        await clear_start_phase(run.tenant_id, run.id)
        if run.context.get("tool_schemas"):
            # The leg's first step, of a run whose tools are known: open its
            # sessions while the model thinks, not on its first call. A step
            # that lists tools opens them on its own path (mcp_warmup).
            mcp_warmup.start_warm_up(run.tenant_id, run.id)
    placed: list[WorkspaceFile] = []
    try:
        result = await _step(
            run_id,
            db,
            run,
            placement=_Placement.of(body.workspace_input if body is not None else None),
            placed=placed,
        )
        result.files = placed
        return result
    except Exception as exc:
        reason, code = limit_reason(exc), status.HTTP_429_TOO_MANY_REQUESTS
        if isinstance(exc, ClassificationViolation):
            reason, code = LOCAL_MODEL_NEEDED, status.HTTP_403_FORBIDDEN
        if reason is None:
            raise
        # A spent quota or a throttling provider is a limit, not a fault: the
        # shell gets a 429 that says which one, and the run gets the same
        # sentence as its failed verdict -- likewise restricted content no model
        # of the run may see, a 403. The shell dies on either and never
        # reaches /finish, so without this the run would end with nothing but
        # a non-zero container exit for an operator to go on.
        logger.warning("run %s: model turn refused: %s", run_id, exc)
        run.context = {
            **run.context,
            "isolated_result": {"status": "failed", "output": reason},
        }
        await db.commit()
        raise HTTPException(code, reason) from exc


#: Said in place of viewed images no model of the run can see.
_NO_VISION = "this run's model cannot see images."


async def _route_step(
    db: DbSession,
    run: m.AgentRun,
    agent: m.Agent,
    ctx: dict[str, Any],
    transcript: list[dict[str, Any]],
    model_config: m.ModelConfig | None,
    *,
    tools: list[NeutralTool],
    contains_restricted: bool,
) -> m.ModelConfig | None:
    """The model a step is sent to: for an Auto config, the tier the router
    picks for it -- on every step, as the in-process engine does -- or None
    to keep the run's own config.

    A step whose transcript holds an image needs a tier that sees images
    (`needs_vision`). When there is none but a tier takes the step without
    the images the agent viewed, vision was the reason: each of those images
    is replaced, in `transcript`, by a note saying so -- an error the model
    reads, never a silent drop -- and the step goes to that tier. A task's
    own images are left alone: the preamble attaches them only for a model
    that sees them. A config that is not Auto and cannot see images gets
    the same note.

    Raises `AutoRouterError` -- `transcript` untouched -- when the router
    picks no tier for any other reason: the caller fails the run with it, as
    the engine does, instead of sending the Auto config itself (which no
    provider serves).

    The router keeps its choice on `run.context["auto_router"]` (the latch);
    it is copied into `ctx`, which /step writes back whole."""
    from oc8.modelrouter.auto_router import is_auto_config, resolve_auto_config

    if model_config is not None and is_auto_config(model_config):
        # The engine's terms: a chat turn is judged by its own message and
        # never by the agent's remembered tier.
        terms = route_terms(ctx, source=run.source, task_text=str(ctx.get("task", "")))

        async def _resolve(entries: list[dict[str, Any]]) -> m.ModelConfig:
            concrete, _decision = await resolve_auto_config(
                db,
                model_config,
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                run=run,
                agent=agent,
                messages=_to_messages(entries),
                tools=tools,
                turn_text=terms.turn_text,
                attached_chars=terms.attached_chars,
                use_affinity=terms.use_affinity,
                needs_vision=holds_images(entries),
                contains_restricted=contains_restricted,
            )
            latch = (run.context or {}).get("auto_router")
            if isinstance(latch, dict):
                ctx["auto_router"] = latch
            return concrete

        try:
            return await _resolve(transcript)
        except AutoRouterError:
            without = list(transcript)
            if (
                not holds_images(transcript)
                or not drop_viewed_images(without, NO_VISION_TIER)
                or holds_images(without)
            ):
                # Not the viewed images -- or the task's own images, which no
                # tier sees either: the router's own reason fails the run.
                raise
        # Vision was the reason only when a tier takes the step without them.
        routed = await _resolve(without)
        transcript[:] = without
        return routed
    if holds_images(transcript) and not config_sees_images(model_config):
        drop_viewed_images(transcript, _NO_VISION)
    return None


async def _step(
    run_id: uuid.UUID,
    db: DbSession,
    run: m.AgentRun,
    *,
    placement: _Placement | None = None,
    placed: list[WorkspaceFile] | None = None,
) -> StepResult:
    # The in-process engine's per-step cancel probe (§7.2), for a container
    # run: an operator cancel, an organisation that may no longer run, or a run
    # that came to act through someone else's account after it received a
    # person's words ends the run here, before another model call. The probe
    # is shared with the MCP gateway's tools/call (`run_stop`); a kind the
    # executor cannot read off run_cancellation is recorded on the run context
    # so it writes that cancellation_kind, not an operator kind.
    stop = await run_stop(db, run)
    if stop is not None:
        ctx = dict(run.context)
        ctx.update(stop.context_patch)
        reason = stop.reason
        closed_step_timing = None
        step_timings = ctx.get("stepTimings") or []
        if step_timings and "_t0" in step_timings[-1]:
            closed_step_timing = finish_step(step_timings[-1])
        run.context = ctx
        # Same in-place mutation reason as the step-limit branch below.
        flag_modified(run, "context")
        await db.commit()
        if closed_step_timing is not None:
            await publish_run_step_timing(
                run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                db=db,
                timing=step_timing_dto(closed_step_timing),
            )
        return StepResult(done=True, text=reason, status_override="interrupted")

    agent, dept, conn, pinned = await _load(db, run)
    max_steps = _max_steps(pinned["definition"], chat_assistant=is_assistant_chat_turn(agent, run))

    ctx = dict(run.context)

    # Same step-limit as the in-process engine's `for steps in range(1,
    # max_steps + 1)` loop bound (§8.3, engine.py's _max_steps): once this
    # many completions have already happened, refuse to place another one
    # rather than letting the shell keep calling this endpoint until its own
    # MAX_ITERS backstop (isolated_shell.py) -- that backstop is deliberately
    # far above any real budget and must never be the thing that actually
    # stops a run. No model call, no cost, on this path -- ctx["steps"] isn't
    # incremented here, so a resumed/retried request stays idempotent.
    # The run's token limit and a call repeated without progress stop it at
    # the same point, for the same reasons as in the engine
    # (oc8.agent.run_limits) -- also with no model call.
    # A chat turn stopped by any of the three still answers (spec §11.1): it
    # goes on to the one tool-less wrap-up completion below instead of ending
    # here.
    wrap_up_ok = wrap_up_applies(run.source, ctx)
    stop_text = (
        STEP_LIMIT_OUTPUT
        if int(ctx.get("steps", 0)) >= max_steps
        else stop_reason(
            pinned["definition"],
            [t for t in ctx.get("stepTimings") or [] if isinstance(t, dict)],
            [c for c in ctx.get("toolCalls") or [] if isinstance(c, dict)],
        )
    )
    limit_wrap_up = (
        stop_text is not None
        and step_limit_wrap_up_applies(run.source, ctx)
        and ctx.get(ENDED_REASON_KEY) != STEP_LIMIT
    )
    if stop_text is not None and not limit_wrap_up:
        # Close any open step timing left by the previous /step→/tool cycle.
        # Without this, `_t0` + step_wall_ms: 0 survive through /finish; the
        # common next-/step finish never runs on this early exit.
        step_timings = ctx.get("stepTimings") or []
        if step_timings and "_t0" in step_timings[-1]:
            closed_step_timing = finish_step(step_timings[-1])
            run.context = ctx
            # `finish_step` mutates `step_timings[-1]` in place, and that's
            # the SAME dict `run.context` (pre-assignment) already holds --
            # so by the time SQLAlchemy compares old vs. new to decide
            # whether this attribute actually changed, both sides already
            # reflect the closed timing and look equal, and the column is
            # silently dropped from the UPDATE. This is the one branch where
            # nothing else in `ctx` changes alongside the close (every other
            # call site also touches the transcript or another key, which
            # saves it from this), so it needs an explicit nudge here.
            flag_modified(run, "context")
            await db.commit()
            # Only now, after the commit that actually persists this entry in
            # `ctx["stepTimings"]`, tell an open tab about it -- publishing
            # any earlier (right when finish_step ran, above) could hand out
            # a live event for a step this request then failed to commit at
            # all, the same ordering `publish_run_tool_call`'s own call site
            # already gets right.
            await publish_run_step_timing(
                run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                db=db,
                timing=step_timing_dto(closed_step_timing),
            )
        # A retried /step after the wrap-up gets that answer again.
        return StepResult(
            done=True,
            text=str(ctx.get(WRAP_UP_ANSWER_KEY) or stop_text),
            status_override="done",
        )

    transcript: list[dict[str, Any]] = list(ctx.get("transcript", []))
    parked_reason = await _finish_elicitation(
        db,
        run,
        dept,
        ctx,
        transcript,
        agent=agent,
        pinned=pinned,
        active_skills=_active_skills_of(
            ctx, await load_assigned_skills(db, agent=agent, tenant_id=run.tenant_id, pinned=pinned)
        ),
        placement=placement,
        placed=placed,
    )
    if parked_reason is not None:
        await db.commit()
        suspended_as, said = parked_reason
        return StepResult(done=True, text=said, status_override=suspended_as)
    tool_schemas_raw: list[dict[str, Any]] = list(ctx.get("tool_schemas", []))

    # Resolved BEFORE seeding, because the preamble's KB retrieval needs the
    # locality to decide what may leave the tenant's region.
    settings = get_settings()
    pinned_model_id = pinned_model_config_id(pinned)
    model_config = await db.get(m.ModelConfig, pinned_model_id) if pinned_model_id else None
    if model_config is not None:
        provider, model = model_config.provider, model_config.model
    else:
        provider = (agent.presentation or {}).get("provider", settings.default_model_provider)
        model = settings.default_model
    # The engine's rule (`pinned_model_locality`): the pinned config's own
    # locality, and an Auto config is local only when every tier is -- never
    # the provider name "auto", which would read as local.
    model_locality = await pinned_model_locality(db, agent, pinned)
    # Whether this run's model can be shown an image at all -- for an Auto
    # config, whether any tier can (the engine's rule). It offers view_images
    # and lets the preamble attach the task's images; kept on the run so
    # /tools knows it too.
    vision = await model_sees_images(db, model_config)
    ctx[VISION_KEY] = vision

    frame = dept.frame if dept is not None else {}
    assigned_skills = await load_assigned_skills(
        db, agent=agent, tenant_id=run.tenant_id, pinned=pinned
    )

    if not transcript:
        # Seed the SAME context the in-process engine seeds -- memory, KB, roster,
        # skills catalog -- via the shared preamble. Seeding only the system prompt
        # (as this endpoint used to) left an isolated agent unable to name a
        # colleague to delegate to or a skill to invoke.
        #
        # Task 7 (chat/instruction-file-attachments): this endpoint calls
        # build_run_preamble directly rather than duplicating its logic, so
        # threading task_images/supports_vision through is a one-line addition
        # here, not a second copy of the branch in preamble.py. This IS the
        # second real call site the in-process engine.py doesn't cover --
        # DockerIsolatedRuntime.execute (runtime/isolated.py) never calls
        # build_run_preamble itself, it just forwards run.context (which
        # already carries "task_images") to the container, which lands here.
        task_images_raw = ctx.get("task_images", [])
        task_images = [
            ImagePart(
                data=await s3.get_object(entry["bucket_key"]),
                content_type=entry["content_type"],
            )
            for entry in task_images_raw
        ]
        supports_vision = vision
        task_row = await db.get(m.Task, run.task_id) if run.task_id is not None else None
        # Overlap MCP tools/list with the preamble: on a cold pool the
        # handshake was ~3s serial before the first model token; running it
        # beside preamble cuts that off the step-1 critical path. Every
        # connected system is listed, not only the oldest — a ticket-and-issue
        # run otherwise never sees Jira. Only the listing overlaps: the logins
        # are resolved first, on `db`, because the preamble uses `db` too and
        # a session refuses two operations at once.
        from oc8.api.mcp_gateway import _connections, listed_connections

        tools_fetch: asyncio.Task[Any] | None = None
        if not tool_schemas_raw:
            conns = await _connections(db, run, dept)
            if conns:
                prepared_tools = await _prepare_connection_tools(
                    db, run=run, dept=dept, conns=conns, pinned=pinned
                )
                tools_fetch = asyncio.create_task(_list_connection_tools(prepared_tools))
        try:
            preamble = await build_run_preamble(
                db,
                agent=agent,
                tenant_id=run.tenant_id,
                task_text=str(ctx.get("task", "")),
                frame=frame,
                model_locality=model_locality,
                caps=resolve_caps(model_config.params if model_config is not None else None),
                max_steps=max_steps,
                task_images=task_images,
                supports_vision=supports_vision,
                task=task_row,
                run_id=run_id,
                pinned=pinned,
            )
            # The notes and lessons it recalled may have marked the run: the
            # row must not be held while the tools are listed and the model
            # thinks. Nothing of this step is stored yet that the transcript
            # would have to come with; a retried step recalls again.
            await store_notes(db, run)
        except BaseException:
            if tools_fetch is not None:
                tools_fetch.cancel()
                try:
                    await tools_fetch
                except (asyncio.CancelledError, Exception):
                    pass
            raise
        transcript = [_from_message(msg) for msg in preamble.messages]
        assigned_skills = preamble.assigned_skills
        # Persisted like transcript/tool_schemas/active_skill_ids: the preamble
        # only runs on a run's FIRST step, so without this every later step of
        # the same run would have to guess -- and it is what forces a restricted
        # run to a local model and keeps it out of the department cache.
        # One-way: a resume leg builds the preamble again on its fresh
        # transcript, and must not clear what an earlier leg of the run read.
        ctx["contains_restricted"] = (
            bool(ctx.get("contains_restricted")) or preamble.contains_restricted
        )
        ctx["has_knowledge"] = preamble.has_knowledge
        ctx["produces_board"] = preamble.produces_board
        ctx["has_web_search"] = preamble.has_web_search
        ctx["web_facts"] = preamble.web_facts
        ctx["world_tools"] = sorted(preamble.world_tools)
        ctx["has_instruction_files"] = preamble.has_instruction_files
        # Persisted like has_knowledge: the chat's base exists from the first
        # large upload, before the turn is sent.
        ctx["has_chat_files"] = await chat_has_files(db, ctx)
        ctx["copilot_permissions"] = sorted(preamble.copilot_permissions)
        ctx["copilot_has_member"] = preamble.copilot_has_member
        # C3 (a later package) reads this back from run.context so the step
        # stamp uses the SAME resolved timezone as A2's "Now" line, instead of
        # re-resolving org.timezone a second time on every later step.
        ctx["tz"] = preamble.tz
        if tools_fetch is not None:
            (
                tool_schemas_raw,
                ctx["tool_routes"],
                unavailable,
                resources,
                prompts,
            ) = await tools_fetch
            from oc8.agent.offering import connection_notes, prompt_sentence, resource_sentence

            notes = connection_notes(unavailable)
            resource_line = resource_sentence(resources)
            prompt_line = prompt_sentence(prompts)
            if resource_line:
                notes.append(resource_line)
            if prompt_line:
                notes.append(prompt_line)
            if notes:
                transcript.append(
                    _from_message(NeutralMessage(role="user", content="\n".join(notes)))
                )
            ctx["unavailable_connections"] = unavailable
            listed_notices = [item["notice"] for item in unavailable if item.get("notice")]
            if listed_notices:
                # Written into this request's copy too: it is written back
                # whole, over what the listing merged into the run.
                ctx["tool_notices"] = listed_notices
        ctx["tool_schemas"] = tool_schemas_raw
        if tools_fetch is not None:
            # Beside the schemas, as the tool gateway keeps it: where each
            # listed tool takes a file (`_call_file_paths`). A run listed
            # before file references has none, and is listed again at /tools.
            ctx["tool_file_arguments"] = _file_arguments_of(tool_schemas_raw)
            ctx["tool_file_connections"] = listed_connections(ctx["tool_routes"])
            ctx["tool_withheld"] = prepared_tools.withheld
            ctx[CONNECTED_KEY] = with_listed(ctx, conns)

    # A resumed leg's first step: the images the run viewed before the pause
    # (`oc8.runtime.isolated`), as one user message after the resume
    # instruction -- shown only to a model that sees images, else dropped.
    carried_images = ctx.pop(CARRIED_IMAGES_KEY, None)
    if vision and (carried_content := carried_images_content(carried_images)):
        transcript.append({"role": "user", "content": carried_content})
        cap_stored_viewed_images(transcript, ctx.get(PENDING_IMAGES_KEY))

    # The images view_images queued during the last /tools: ONE user message,
    # after every tool result of that turn -- no provider takes an image in a
    # tool result, and nothing may come between a turn's calls and results.
    # The transcript then keeps only the newest few (`cap_viewed_images`).
    pending_images = ctx.pop(PENDING_IMAGES_KEY, None)
    if isinstance(pending_images, list) and pending_images:
        transcript.append(
            {
                "role": "user",
                "content": viewed_images_content(
                    [e for e in pending_images if isinstance(e, dict)],
                    None if vision else _NO_VISION,
                ),
            }
        )
        cap_viewed_images(transcript)

    # Run inputs (spec §3.2), consumed in THIS request's transaction: the stamp
    # commits together with the `ctx["transcript"]` that carries the message
    # (the one commit at the bottom of the step loop), so a step that dies
    # before it rolls both back and the input waits for the next /step.
    from oc8.runtime.run_inputs import consume_run_inputs, format_input_message, step_hint

    consumed_inputs = await consume_run_inputs(db, run_id=run.id, step=step_hint(ctx))
    for item in consumed_inputs:
        # On `ctx`, which commits with the transcript: an UPDATE here would
        # hold the run's row for the whole model call.
        ctx = with_text_author(ctx, item.author_member_id)
        transcript.append(
            _from_message(
                NeutralMessage(
                    role="user", content=format_input_message(item.author_name, item.text)
                )
            )
        )

    mcp_tools = [
        NeutralTool(
            name=t["name"],
            description=t.get("description", ""),
            parameters=t.get("parameters", {"type": "object", "properties": {}}),
            annotations=t.get("annotations"),
        )
        for t in tool_schemas_raw
    ]
    # Active skills live in the run context, not in a local variable: every step is
    # a separate request with a fresh session, so there is no loop to hold them.
    active_ids = {str(s) for s in ctx.get("active_skill_ids", [])}
    active_skills = [s for s in assigned_skills if str(s.skill_version_id) in active_ids]
    # Read back what the preamble determined on the FIRST step. Defaulting to
    # False keeps a run already in flight (whose ctx predates this) working.
    contains_restricted = bool(ctx.get("contains_restricted", False))
    has_knowledge = bool(ctx.get("has_knowledge", False))
    produces_board = bool(ctx.get("produces_board", False))
    has_instruction_files = bool(ctx.get("has_instruction_files", False))
    copilot_permissions = frozenset(ctx.get("copilot_permissions", []))
    # Absent on a run already in flight: keep offering; the dispatch refuses.
    copilot_has_member = bool(ctx.get("copilot_has_member", True))

    # This endpoint only ever runs for a containerized runtime (the in-process
    # engine calls offered_tools directly, never over HTTP). A real runtime
    # plugin (e.g. claude_code_runtime) has its own local file tools, so only
    # offer write_output_file -- and, for the same reason, run_shell -- for
    # the builtin isolated shell, which has none of its own (using the run's
    # PINNED runtime_ref, not the live row). run_program rides the same shell
    # gate and additionally requires caps.code_mode. run_shell asks
    # `runs_shell_work`, the rule that also decides which skills reach an
    # agent by themselves (`skills.runtime.auto_assigned_skills`).
    runtime_ref = pinned["runtime_ref"]
    offer_write_output_file = not runtime_ref or runtime_ref == BUILTIN_ISOLATED_RUNTIME_REF
    offer_run_shell = runs_shell_work(agent, runtime_ref=runtime_ref)
    from oc8.agent.harness.caps import caps_for_active_skills

    caps = caps_for_active_skills(
        resolve_caps(model_config.params if model_config is not None else None),
        active_skills,
    )
    edition = await edition_offer(
        run.tenant_id,
        door=await rights_chat_door(db, run),
        taken=_taken_tool_names(ctx, assigned_skills),
        chat_mode=mode_from_context(ctx),
    )
    tools = offered_tools(
        agent,
        is_team_lead=bool(pinned["is_team_lead"]),
        assigned_skills=assigned_skills,
        active_skills=active_skills,
        mcp_tools=mcp_tools,
        has_knowledge=has_knowledge or has_released_knowledge(ctx),
        produces_board=produces_board,
        has_instruction_files=has_instruction_files,
        copilot_permissions=copilot_permissions,
        copilot_has_member=copilot_has_member,
        has_context=has_readable_context(ctx),
        has_chat_files=bool(ctx.get("has_chat_files", False)),
        submit_result=submit_result_tool(result_request_of(ctx)),
        offer_web_search=bool(ctx.get("has_web_search", False)),
        world_tools=frozenset(ctx.get("world_tools", [])),
        offer_write_output_file=offer_write_output_file,
        offer_run_shell=offer_run_shell,
        offer_run_program=caps.code_mode,
        offer_view_images=vision,
        chat_mode=mode_from_context(ctx),
        copilot_door=await rights_door(db, run) if agent.is_tenant_assistant else None,
        edition_tools=edition.neutral_tools(),
        temporary_chat=await in_temporary_chat(db, ctx),
        offer_fetch_url=fetch_url_offered(
            agent,
            source=run.source,
            context=ctx,
            skill_texts=[s.definition.instruction for s in active_skills],
        ),
    )
    # Code mode (ruling 6): seed the generated SDK once tools are known so
    # every later /step can return it as sdk_py for the shell to write.
    if caps.code_mode and not ctx.get("oc8_tools_py"):
        ctx["oc8_tools_py"] = render_oc8_tools(tools)

    # See stages/d_todo: a continuation round never crosses a /step HTTP call
    # here -- the shell must never see an intermediate "no tool calls yet"
    # response, since its own loop protocol (isolated_shell.py) has no "keep
    # going anyway" path and would just end the run. So the whole nudge-and-
    # retry cycle happens in this one call via the internal loop below. The
    # round counter is therefore reset per request on purpose (it never has to
    # survive past this one call) -- a known asymmetry with the in-process
    # engine, which counts rounds per run; spec §1.1, package 6.
    harness = Harness.from_run_context(
        ctx,
        caps=caps,
    )
    harness.state.todo_rounds = 0

    skill_tool_names = frozenset(s.tool_name for s in assigned_skills)
    from oc8.agent.offering import allowed_connections_for_skills, connection_by_tool

    raw_notes = _mcp_params(conn).get("tool_notes") if conn is not None else None
    tool_notes = raw_notes if isinstance(raw_notes, dict) else None
    routes = ctx.get("tool_routes") if isinstance(ctx.get("tool_routes"), dict) else {}
    required = [req.tool for skill in active_skills for req in skill.definition.requires_tools]
    resolved_tools, catalog = select_completion_tools(
        tools,
        control_names=CONTROL_TOOL_NAMES | edition.names,
        skill_names=skill_tool_names,
        mission=str(ctx.get("task", "")),
        skill_texts=[s.definition.instruction for s in active_skills],
        pinned=list(harness.state.pinned_tools),
        tool_list_may_change=harness.caps.tool_list_may_change,
        mcp_connection=conn.name if conn is not None else None,
        tool_notes=tool_notes,
        find_tools=FIND_TOOLS,
        procedure_texts=_procedure_texts(active_skills),
        connection_by_tool=connection_by_tool(routes),
        allowed_connections=allowed_connections_for_skills(routes, required),
    )
    harness.state.tool_catalog = catalog
    harness.state.unavailable_connections = list(ctx.get("unavailable_connections") or [])
    # An Auto config is routed to a tier on every step; a step whose
    # transcript holds an image must reach a model that sees it.
    try:
        routed = await _route_step(
            db,
            run,
            agent,
            ctx,
            transcript,
            model_config,
            tools=resolved_tools,
            contains_restricted=contains_restricted,
        )
    except AutoRouterError as exc:
        # The engine's answer (engine.py): the run fails, visibly, with the
        # router's reason -- never the Auto config sent as it is.
        failed = f"Auto model router misconfigured: {exc}"
        await record_activity(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            status="warning",
            message=f"{agent.name}: auto router misconfigured: {exc}",
        )
        harness.store(ctx)
        ctx["transcript"] = transcript
        ctx["isolated_result"] = {"status": "failed", "output": failed}
        run.context = ctx
        flag_modified(run, "context")
        await db.commit()
        if consumed_inputs:
            from oc8.runtime.run_inputs import publish_inputs_consumed

            await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=consumed_inputs)
        return StepResult(done=True, text=failed, status_override="failed")
    if routed is not None:
        model_config, provider, model = routed, routed.provider, routed.model
    needs_vision = holds_images(transcript)
    # Shared with the in-process engine so sampling cannot drift between the
    # two runtimes -- see oc8.modelrouter.sampling.
    resolved_params = resolve_params(model_config, agent=agent, definition=pinned["definition"])
    # Must match what fallback.py's own base_url resolution will actually
    # send for this provider (params override, else the tenant's bound
    # credential) -- see agent/engine.py's identical comment.
    resolved_base_url = (
        (model_config.params or {}).get("base_url") if model_config is not None else None
    ) or await resolve_model_base_url(
        db,
        tenant_id=run.tenant_id,
        provider=provider,
        credential_id=model_config.credential_id if model_config is not None else None,
    )

    async def _live_token_delta(text: str) -> None:
        # Same Live Log parity as the in-process engine's own callback
        # (agent/engine.py's _live_token_delta) -- transient, no DB write,
        # since the full text still lands durably below once the turn
        # completes (ctx["transcript"] + the final db.commit()).
        await publish_run_token_delta(
            run.tenant_id,
            run_id=run.id,
            agent_id=run.agent_id,
            db=db,
            text=text,
            step=live_step["no"],
        )

    # The step a live answer or reasoning fragment belongs to; set as each step opens.
    live_step = {"no": 0}

    async def _live_reasoning_delta(text: str) -> None:
        # Same no-DB-write rule as _live_token_delta: the step's reasoning
        # lands on its stepTimings entry (note_reasoning) when it ends.
        await publish_run_reasoning_delta(
            run.tenant_id,
            run_id=run.id,
            agent_id=run.agent_id,
            db=db,
            step=live_step["no"],
            text=text,
        )

    async def _complete(
        msgs: list[NeutralMessage],
        sampling_params: ModelParams,
        req_id: uuid.UUID,
        *,
        publish: bool = True,
        timing: StreamTiming | None = None,
        tls: list[NeutralTool] | None = None,
        is_answer: bool = True,
    ) -> Any:
        return await accumulate_stream(
            stream_completion_with_fallback(
                db,
                get_model_router(),
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                primary=model_config,
                no_config_provider=provider,
                no_config_model=model,
                messages=msgs,
                tools=resolved_tools if tls is None else tls,
                params=sampling_params,
                request_id=req_id,
                contains_restricted=contains_restricted,
                needs_vision=needs_vision,
            ),
            on_text=_live_token_delta if publish else None,
            is_answer=is_answer,
            on_reasoning=_live_reasoning_delta if publish else None,
            timing=timing,
        )

    # The person this step's usage is booked to, resolved on the first record
    # of the request and reused for the rest (Cost Center per member).
    usage_member: list[uuid.UUID | None] = []

    async def _usage_member() -> uuid.UUID | None:
        if not usage_member:
            usage_member.append(await usage_member_id(db, run))
        return usage_member[0]

    async def _record(res: Any, req_id: uuid.UUID) -> None:
        await record_usage(
            db,
            tenant_id=run.tenant_id,
            request_id=req_id,
            model=res.model,
            provider=res.provider,
            tokens_in=res.usage.tokens_in,
            tokens_out=res.usage.tokens_out,
            cache_read_tokens=res.usage.cache_read_tokens,
            cache_write_tokens=res.usage.cache_write_tokens,
            agent_id=agent.id,
            department_id=agent.department_id,
            member_id=await _usage_member(),
        )

    async def _compact() -> None:
        summary_request_id = uuid.uuid4()
        current_messages = _to_messages(transcript)
        summary_result = await _complete(
            [
                *current_messages,
                NeutralMessage(role="user", content=compaction_instruction()),
            ],
            resolved_params,
            summary_request_id,
            publish=False,
            is_answer=False,
        )
        await _record(summary_result, summary_request_id)
        rebuilt = rebuild_transcript(
            current_messages,
            summary=summary_result.text,
            ledger_block=render_ledger_block(harness.state.ledger),
            skill_blocks=[
                _instruction_for(skill, harness, files_path=_skill_files_path(ctx, skill))
                for skill in active_skills
            ],
        )
        transcript[:] = [_from_message(message) for message in rebuilt]
        harness.state.compactions += 1
        harness.state.last_compacted_step = harness.state.step_no
        harness.state.ledger_sent_hash = ledger_fingerprint(harness.state.ledger)

    async def _wrap_up_answer(rec: dict[str, Any] | None = None) -> str:
        """The engine's `_wrap_up_answer`: one completion without tools on this
        step's route, booked like a step; its text is the reply, else the
        localized line (spec §11.1)."""
        said, plain = fallback_terms(ctx)
        req_id = uuid.uuid4()
        shaped, _ = mask_observations(
            _to_messages(transcript),
            step_no=harness.state.step_no,
            ledger=harness.state.ledger,
        )
        try:
            res = await _complete(
                wrap_up_messages(
                    shaped,
                    context_window_tokens=harness.caps.context_window_tokens,
                    question_text=fallback_terms(ctx)[0],
                    facts=ctx.get("web_facts"),
                ),
                with_prompt_cache_key(resolved_params, str(run.id)),
                req_id,
                tls=[],
            )
        except Exception:
            logger.warning("run %s: the wrap-up answer failed", run.id, exc_info=True)
            return wrap_up_reply(None, turn_text=said, run_id=run.id, plain=plain)
        await _record(res, req_id)
        if rec is not None:
            note_usage(rec, res.usage, max_tokens=resolved_params.max_tokens)
        return wrap_up_reply(res.text, turn_text=said, run_id=run.id, plain=plain)

    if limit_wrap_up:
        step_timings = ctx.setdefault("stepTimings", [])
        closed = (
            [finish_step(step_timings[-1])] if step_timings and "_t0" in step_timings[-1] else []
        )
        harness.state.step_no = int(ctx.get("steps", 0)) + 1
        wrap_rec = start_step(harness.state.step_no)
        step_timings.append(wrap_rec)
        # Links are vetted by the executor, as for every isolated reply.
        answer = await _wrap_up_answer(wrap_rec)
        note_tools(wrap_rec, 0)
        closed.append(finish_step(wrap_rec))
        ctx[ENDED_REASON_KEY] = STEP_LIMIT
        ctx[WRAP_UP_ANSWER_KEY] = answer
        harness.store(ctx)
        ctx["transcript"] = transcript
        run.context = ctx
        flag_modified(run, "context")
        await db.commit()
        if consumed_inputs:
            from oc8.runtime.run_inputs import publish_inputs_consumed

            await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=consumed_inputs)
        for timing in closed:
            await publish_run_step_timing(
                run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                db=db,
                timing=step_timing_dto(timing),
            )
        return StepResult(done=True, text=answer, status_override="done")

    # Step timings this request finishes but doesn't publish immediately --
    # every close below shares the one commit at the bottom of this loop
    # (`run.context = ctx; await db.commit()`), so publishing has to wait
    # until that commit actually lands, not at the moment finish_step runs.
    finished_step_timings: list[dict[str, Any]] = []
    #: Ids of the calls /step answered itself (`_answer_withheld_local_calls`).
    handed: set[str] = set()
    #: The wrap-up answer that replaces an empty last step, if one was made.
    wrapped_text: str | None = None
    #: Why the run stopped while this step's model call ran (asked again
    #: before the wrap-up, which is a billed call of its own).
    stopped_text: str | None = None

    while True:
        ledger_hash = ledger_fingerprint(harness.state.ledger)
        if ledger_hash != harness.state.ledger_sent_hash:
            transcript.append(
                _from_message(
                    NeutralMessage(
                        role="user",
                        content=render_ledger_block(harness.state.ledger),
                    )
                )
            )
            harness.state.ledger_sent_hash = ledger_hash

        # Mirror engine.py's per-iteration step stamp: this /step is about to
        # take step ctx["steps"]+1, which is what ctx["steps"] becomes after
        # the completion below.
        harness.state.step_no = int(ctx.get("steps", 0)) + 1
        if should_compact(harness.state, harness.caps):
            await _compact()
        resolved_messages, harness.state.masked = mask_observations(
            _to_messages(transcript),
            step_no=harness.state.step_no,
            ledger=harness.state.ledger,
        )
        request_id = uuid.uuid4()
        # Close any prior open step (tool waits from /tool) before opening the
        # next model-step record. Same key the in-process engine merges via
        # executor.py.
        step_timings = ctx.setdefault("stepTimings", [])
        if step_timings and "_t0" in step_timings[-1]:
            finished_step_timings.append(finish_step(step_timings[-1]))
        step_rec = start_step(harness.state.step_no)
        step_timings.append(step_rec)
        live_step["no"] = harness.state.step_no
        step_probe = StreamTiming()

        # Department prompt caching, through the SAME helper the in-process engine
        # uses (oc8.agent.cache_flow) -- an isolated deployment must not silently
        # render a settings toggle and a savings figure that do nothing.
        async def _cache_lookup(msgs: list[NeutralMessage]) -> tuple[str | None, Any]:
            return await cache_flow.lookup(
                department=dept,
                tenant_id=run.tenant_id,
                department_id=agent.department_id,
                provider=provider,
                model=model,
                base_url=resolved_base_url,
                messages=msgs,
                tools=resolved_tools,
                params=resolved_params,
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
            stamped = with_prompt_cache_key(sampling_params, str(run.id))
            try:
                return (
                    await _complete(resolved_messages, stamped, req_id, timing=step_probe),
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
                    _to_messages(transcript),
                    step_no=harness.state.step_no,
                    ledger=harness.state.ledger,
                )
                key, _ = await _cache_lookup(resolved_messages)
                retry_request_id = uuid.uuid4()
                return (
                    await _complete(
                        resolved_messages,
                        stamped,
                        retry_request_id,
                        timing=step_probe,
                    ),
                    retry_request_id,
                )

        # Every model turn is metered HERE, because this is where an isolated run's
        # turns happen -- the container holds no keys and never calls a provider. Same
        # record the in-process engine writes after its own turn (§15.3): without it a
        # deployment on OC8_AGENT_ISOLATION=true bills nothing and its budgets never
        # fill, so the runtime's budget gate could never fire.
        # engine.py's `model_silent`: set once the model went silent this step.
        model_silent = False
        if cached_result is not None:
            result = cached_result
            note_model(step_rec, model_wait_ms=0, ttft_ms=None)
            # Nothing new was stored this step -- a leftover key from an earlier
            # step must not be invalidated by a LATER step's tool failure (see
            # the pop below).
            ctx.pop("pending_cache_key", None)
            await record_usage(
                db,
                tenant_id=run.tenant_id,
                request_id=request_id,
                model=result.model,
                provider=result.provider,
                tokens_in=0,
                tokens_out=0,
                agent_id=agent.id,
                department_id=agent.department_id,
                cache_hit=True,
                saved_tokens_in=result.usage.tokens_in,
                saved_tokens_out=result.usage.tokens_out,
                member_id=await _usage_member(),
            )
        else:

            async def _given_up(
                exc: StreamEndedEarly, asked_at: float, msgs: list[NeutralMessage]
            ) -> Any:
                """engine.py's `_given_up`: the step an abandoned stream
                stands for on a chat turn; any other run fails as it did on a
                timeout, with what the call used booked first."""
                nonlocal model_silent
                if not wrap_up_ok:
                    usage = abandoned_usage(exc, msgs)
                    if usage is not None:
                        await _record(
                            no_answer(*abandoned_model(exc, provider, model), usage),
                            uuid.uuid4(),
                        )
                    raise exc
                given, model_silent, _live_note = given_up_step(
                    exc,
                    provider=provider,
                    model=model,
                    messages=msgs,
                    turn_text=fallback_terms(ctx)[0],
                    waited_s=_clock() - asked_at,
                    stall_seconds=get_settings().model_stream_stall_seconds,
                )
                if given.usage.tokens_in or given.usage.tokens_out:
                    await _record(given, uuid.uuid4())
                return given

            asked_at = _clock()
            try:
                result, request_id = await _complete_with_overflow_retry(
                    resolved_params,
                    request_id,
                )
            except StreamEndedEarly as exc:
                # See engine.py: for a chat turn an empty step, asked again
                # below unless the model is plainly not answering.
                result = await _given_up(exc, asked_at, resolved_messages)
            else:
                await _record(result, request_id)
                note_usage(step_rec, result.usage, max_tokens=resolved_params.max_tokens)
            retry_params = bumped_for_length_retry(resolved_params, provider=provider)
            if (
                truncated_without_answer(result)
                # Already at the provider's cap: a retry could only fail the
                # same way again.
                and retry_params.max_tokens > resolved_params.max_tokens
            ):
                # See engine.py's identical check: a reasoning-capable model can
                # spend its whole completion budget on hidden reasoning and hit
                # max_tokens before writing anything visible. One retry with
                # double the budget, before this silently reads as the run being
                # finished with nothing actually done.
                retry_request_id = uuid.uuid4()
                result, retry_request_id = await _complete_with_overflow_retry(
                    retry_params,
                    retry_request_id,
                )
                await _record(result, retry_request_id)
                note_usage(step_rec, result.usage, max_tokens=retry_params.max_tokens)
            if (
                wrap_up_ok
                and not model_silent
                and not harness.state.empty_step_retried
                and is_empty_step(result)
            ):
                # engine.py's empty-answer retry: once, tools still offered,
                # after a Stop check; empty again, the wrap-up answers.
                harness.state.empty_step_retried = True
                late_stop = await run_stop(db, run)
                if late_stop is not None:
                    ctx.update(late_stop.context_patch)
                    stopped_text = late_stop.reason
                else:
                    empty_request_id = uuid.uuid4()
                    asked_at = _clock()
                    try:
                        result, empty_request_id = await _complete_with_overflow_retry(
                            resolved_params,
                            empty_request_id,
                        )
                    except StreamEndedEarly as exc:
                        result = await _given_up(exc, asked_at, resolved_messages)
                    else:
                        await _record(result, empty_request_id)
                        note_usage(step_rec, result.usage, max_tokens=resolved_params.max_tokens)
            if not model_silent:
                # Never an abandoned call's stand-in or half answer.
                await cache_flow.store_if_matching(key, result, provider=provider, model=model)
            note_reasoning(step_rec, result.reasoning, dropped=result.reasoning_dropped)
            note_model(
                step_rec,
                model_wait_ms=step_probe.model_wait_ms,
                ttft_ms=step_probe.ttft_ms,
            )
            # Read by /tool below, once this step's requested tool calls come back
            # and any of them turns out to have failed for real (see that
            # endpoint's own invalidate call) -- store_if_matching can't know that
            # yet, since it runs before any tool call this completion requested
            # has executed. Same fix as agent/engine.py's step loop, adapted to
            # this endpoint's split /step + /tool request cycle: there is no
            # single in-process loop here to hold the key across both calls, so
            # it travels on the run's own context instead.
            ctx["pending_cache_key"] = key

        harness.state.last_prompt_tokens = (
            result.usage.tokens_in
            if result.usage.tokens_in > 0
            else prompt_token_fallback(resolved_messages)
        )
        # Before anything is booked against a call id: one reused -- in this
        # turn, earlier in the run, or by a claimed approval -- is renamed,
        # here and in what the model sees.
        unique_call_ids(result.tool_calls, _taken_call_ids(transcript, ctx))
        # A file named by its name is pinned to its id before the call is
        # recorded, handed to the shell or decided (`/tools` pins again, and
        # refuses a name it cannot pin).
        for t in result.tool_calls:
            t.arguments, _ = await _pin_call_files(db, run, ctx, t.name, t.arguments)
        transcript.append(
            _from_message(
                NeutralMessage(
                    role="assistant",
                    content=result.text,
                    tool_calls=result.tool_calls,
                    # Anthropic's signed thinking blocks, which the next call
                    # must repeat ahead of these tool calls.
                    replay_blocks=list(result.replay_blocks),
                )
            )
        )
        ctx["steps"] = int(ctx.get("steps", 0)) + 1

        # A chat turn cut off without an answer is answered by the wrap-up
        # below instead of failing (engine.py, empty-answer round).
        truncated_empty = truncated_without_answer(result) and not wrap_up_ok
        # The model declined the request (HTTP 200, "refusal"): whatever it
        # wrote before that is not an answer -- see engine.py's identical check.
        refused = result.stop_reason == "refusal" and not result.tool_calls
        verdict = None
        if not result.tool_calls and not truncated_empty and not refused:
            # D1 through the shared Harness: the model tried to finish while
            # its own todo_write checklist still has open items.
            open_todos = [t for t in ctx.get("todos", []) if t.get("status") != "completed"]
            # Only a run that owes a result looks for it, with a fresh read:
            # submit_result merged it into the run mid-request. Every other
            # step skips the read.
            result_missing = False
            if (result_request := result_request_of(ctx)) is not None:
                await db.refresh(run, ["context"])
                fresh_ctx = run.context if isinstance(run.context, dict) else {}
                result_missing = result_request.result_key not in fresh_ctx
            verdict = harness.may_finish(
                open_todos,
                can_continue=int(ctx["steps"]) < max_steps,
                procedures=_active_procedures(active_skills),
                result_missing=result_missing,
            )
            if not verdict.ok:
                note_tools(step_rec, 0)
                finished_step_timings.append(finish_step(step_rec))
                transcript.append(
                    _from_message(NeutralMessage(role="user", content=verdict.reminder or ""))
                )
                continue
        if not result.tool_calls:
            note_tools(step_rec, 0)
            if (
                wrap_up_ok
                and stopped_text is None
                and not truncated_empty
                and not refused
                and not (result.text or "").strip()
            ):
                # The last step wrote nothing -- after tools ran, or empty
                # even when asked again: the person would read "no answer"
                # (spec §11.1, empty-answer round).
                late_stop = await run_stop(db, run)
                if late_stop is not None:
                    ctx.update(late_stop.context_patch)
                    stopped_text = late_stop.reason
                else:
                    if model_silent:
                        # The model is not answering: a wrap-up call would
                        # only wait on it once more (engine.py).
                        said, plain = fallback_terms(ctx)
                        wrapped_text = wrap_up_reply(
                            None, turn_text=said, run_id=run.id, plain=plain
                        )
                    else:
                        # Its tokens are this step's.
                        wrapped_text = await _wrap_up_answer(step_rec)
            finished_step_timings.append(finish_step(step_rec))
        else:
            answered = await _answer_withheld_local_calls(
                db,
                run=run,
                agent=agent,
                calls=result.tool_calls,
                tools=tools,
                mode=mode_from_context(ctx),
                transcript=transcript,
            )
            handed |= answered
            if answered and len(answered) == len(result.tool_calls):
                # Nothing left for the shell this turn: the model hears the
                # refusal and decides again, within the step budget.
                note_tools(step_rec, 0)
                finished_step_timings.append(finish_step(step_rec))
                if int(ctx["steps"]) < max_steps:
                    continue
        break

    harness.store(ctx)
    ctx["transcript"] = transcript
    # Before the commit: a local call's approval is claimed here, in the
    # transaction that writes `ctx` back (`_local_allowed`).
    # The agent's guardrail rules for this /step: the local calls' gate and
    # the batching hint below are judged as /tools judges the call.
    step_guardrails = await _guardrails(db, agent=agent, pinned=pinned, dept=dept)
    local_names, local_ids = await _local_allowed(
        db,
        run,
        tools,
        mode_from_context(ctx),
        calls=[t for t in result.tool_calls if t.id not in handed],
        harness=harness,
        conn=conn,
        pinned=pinned,
        active_skills=active_skills,
        ctx=ctx,
        guardrails=step_guardrails,
    )
    run.context = ctx
    await db.commit()
    if consumed_inputs:
        from oc8.runtime.run_inputs import publish_inputs_consumed

        await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=consumed_inputs)
    # Only now, after the commit that actually persists these entries in
    # `ctx["stepTimings"]`, tell an open tab about them -- publishing any
    # earlier (right when finish_step ran, above) could hand out a live
    # event for a step this request then failed to commit at all.
    for timing in finished_step_timings:
        await publish_run_step_timing(
            run.tenant_id,
            run_id=run.id,
            agent_id=run.agent_id,
            db=db,
            timing=step_timing_dto(timing),
        )

    # Reaching here with no tool call and open todos means the round cap (or
    # the step budget) was hit, not that everything got done -- say so in the
    # output instead of silently looking like a clean finish, same as
    # engine.py's identical check (see todo_continuation_exhausted_note).
    if stopped_text is not None:
        return StepResult(done=True, text=stopped_text, status_override="interrupted")
    step_text = result.text if wrapped_text is None else wrapped_text
    if verdict is not None and verdict.exhausted_note is not None:
        step_text = f"{step_text}\n\n{verdict.exhausted_note}"
    elif refused:
        step_text = refusal_message()
    elif truncated_empty:
        # Otherwise this ends as status_override="failed" with an empty
        # text, the shell forwards that empty text to /finish verbatim, and
        # the run closes with no diagnosable reason anywhere -- see
        # engine.py's identical check, whose RunResult.output already carries
        # this same message for the in-process path.
        step_text = budget_exhausted_message(
            int(step_rec.get("max_tokens") or resolved_params.max_tokens)
        )

    # Spec §3.5: a turn's leading run of ALLOW-decision, read-tier,
    # non-control, non-outward tool calls may dispatch concurrently instead
    # of one at a time -- but unlike the in-process engine (engine.py), this
    # endpoint never dispatches anything itself. It only ANNOTATES which
    # calls are safe to batch; isolated_shell.py, on the other side of the
    # HTTP boundary, is the one that actually fires them concurrently.
    # /tool's own `_authorize`+`required_right` (reading real, current, not
    # pre-computed state) stays completely unconditional for every call --
    # this tier is a client-side batching hint, never a bypass.
    caps = resolve_caps(model_config.params if model_config is not None else None)
    scopes = _manifest_scopes(conn)
    skill_tool_names = frozenset(s.tool_name for s in assigned_skills)
    cfg = _mcp_params(conn) if conn is not None else {}
    value_spec = cfg.get("value_spec") if isinstance(cfg.get("value_spec"), dict) else None
    guardrail_attribute_specs = _manifest_guardrail_attributes(conn)
    focus_spec = cfg.get("focus_spec") if isinstance(cfg.get("focus_spec"), dict) else None
    outward_tools = cfg.get("outward_tools") if isinstance(cfg.get("outward_tools"), list) else None
    tool_tiers: dict[str, str] = {}
    if caps.parallel_tool_calls:
        for t in result.tool_calls:
            if (
                t.name in CONTROL_TOOL_NAMES
                or t.name in skill_tool_names
                or registered_edition_tool(t.name) is not None
            ):
                break
            offered = next((tool for tool in tools if tool.name == t.name), None)
            pre_tier = classify_tier(
                t.name,
                scopes=scopes,
                config=cfg,
                annotations=offered.annotations if offered is not None else None,
                arguments=strip_justification(t.arguments)[0],
            )
            if conn is not None and guardrail_lookup.planned_reads(
                step_guardrails,
                connection=conn.name,
                tool=t.name,
                tier=pre_tier,
                right=required_right(t.name, scopes),
                arguments=t.arguments,
                config=cfg,
            ):
                # A call whose rules read a record is never a batching hint:
                # its lookup runs in /tool.
                break
            # A hint only, and no lookup: record fields are doubt.
            pre_decision = _authorize(
                agent,
                t,
                frame=frame,
                guardrails=step_guardrails,
                tier=pre_tier,
                input_schema=offered.parameters if offered is not None else None,
                skill_tool_names=skill_tool_names,
                delegation_depth=int(ctx.get("delegation_depth", 0)),
                skill_thresholds=_skill_guard(active_skills, value_spec)[0],
                connection_key=conn.name if conn is not None else None,
                tool_scopes=scopes,
                value_spec=_skill_guard(active_skills, value_spec)[1],
                guardrail_attribute_specs=guardrail_attribute_specs,
                recipient_fields=_declared_recipient_fields(
                    conn.config if conn is not None else None
                ),
                # A hint only, but it must agree with /tools: a call the mode
                # withholds is not a batchable read.
                chat_mode=mode_from_context(ctx),
                config=cfg,
            )
            if pre_decision.effect is not Effect.ALLOW:
                break
            if pre_tier != "read":
                break
            # An outward-declared call (spec B8) breaks the run even though
            # required_right would call it "read" too -- batching it would
            # let two concurrent /tool POSTs both read "not yet delivered"
            # from check_outward before either commits.
            skip = cfg.get("outward_skip_spec") if isinstance(cfg, dict) else None
            if (
                outward_target(t.name, t.arguments, focus_spec, outward_tools, skip_spec=skip)
                is not None
            ):
                break
            if guardrail_runtime.usage_limits(
                step_guardrails,
                connection=conn.name if conn is not None else None,
                tool=t.name,
                tier=pre_tier,
                right=required_right(t.name, scopes),
                config=cfg,
                arguments=t.arguments,
            ):
                break
            tool_tiers[t.id] = "read"

    # Where each called tool takes a file: the shell hands a /workspace path
    # named there over as a file of the run and passes its id instead.
    remembered = ctx.get("tool_file_arguments")
    file_arguments = (
        remembered if isinstance(remembered, dict) else _file_arguments_of(tool_schemas_raw)
    )
    return StepResult(
        done=not result.tool_calls and int(ctx["steps"]) <= max_steps,
        text=step_text,
        tool_calls=[
            {
                "id": t.id,
                "name": t.name,
                "arguments": t.arguments,
                "tier": tool_tiers.get(t.id, "modify"),
                **({"file_arguments": file_arguments[t.name]} if t.name in file_arguments else {}),
            }
            for t in result.tool_calls
            if t.id not in handed
        ],
        # Truncated even after the retry above -- never let the shell read
        # this as "done" (see engine.py's identical check for why).
        status_override="failed" if truncated_empty or refused else None,
        parallel_tool_calls=caps.parallel_tool_calls,
        sdk_py=str(ctx.get("oc8_tools_py") or ""),
        local_allowed=local_names,
        local_allowed_calls=local_ids,
        declared={
            tool.name: sorted(properties)
            if isinstance(properties := tool.parameters.get("properties"), dict)
            else []
            for tool in tools
            if tool.name in {t.name for t in result.tool_calls}
        },
    )


# --------------------------------------------------------------------- tool


class ToolBody(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any] = {}
    #: Present only for run_shell: isolated_shell.py already executed the
    #: command locally before this POST (see its module docstring) -- this is
    #: the already-computed result to record, not to execute.
    local_result: dict[str, Any] | None = None


class ToolResult(BaseModel):
    status: str  # ok | denied | waiting_for_approval | waiting_for_input
    output: str = ""
    spill: dict[str, str] | None = None  # {filename, content} for the shell mirror
    #: A rehearsal's call that was recorded, not run (agent/rehearsal.py).
    simulated: bool = False
    #: Only for a /tools call that sent `workspace_input`: the shell that will
    #: write them.
    files: list[WorkspaceFile] = []


class ToolsBody(BaseModel):
    calls: list[ToolBody]
    #: The names already in the run's /workspace/input, listed by the shell
    #: just before this POST. Sent only by a shell that writes the files a
    #: result carries (`ToolResult.files`); without it, no bytes come back and
    #: the model is told the file id only.
    workspace_input: list[str] | None = None


class ToolsResult(BaseModel):
    results: list[ToolResult]


def _department_key(agent: m.Agent, dept: m.Department | None) -> tuple[Any, ...]:
    """What a batch memo built under a department depends on: the department,
    its frame as it is now, and the agent's own threshold. A tightened frame
    or a moved agent is a new key, so the memo is built again."""
    return (
        dept.id if dept is not None else None,
        json.dumps(dept.frame if dept is not None else {}, sort_keys=True, default=str),
        guardrail_runtime.threshold_of(agent.presentation),
    )


@dataclass
class _ToolsBatch:
    """What one /tools request (or /tool) builds once and its calls share:
    the run's pinned configuration and the memos of what cannot change a
    gate verdict while their key stays the same.

    Never memoised: the agent, its department and frame, the bound
    connection (`_live_state`), the access decision (`run_mcp_env`), the
    usage limit, approvals and every check a call runs itself. Each memo is
    keyed on the live inputs it depends on, so a change between two calls
    of the batch rebuilds it."""

    pinned: Mapping[str, Any]
    assigned_skills: list[LoadedSkill]
    #: What the skills were loaded for: the agent's department (assignments
    #: reach an agent through it) and the mark of its assignments, its
    #: department's owner and that owner's confirmations (`_skills_mark`),
    #: read live with every call.
    skills_key: tuple[uuid.UUID | None, str]
    _editions: dict[tuple[Any, ...], EditionOffer] = field(default_factory=dict)
    _guardrails: dict[tuple[Any, ...], GuardrailContext] = field(default_factory=dict)
    _connections: dict[tuple[Any, ...], list[m.McpConnection]] = field(default_factory=dict)
    #: The rows of those lists that were connected when listed.
    _connected_when_listed: set[uuid.UUID] = field(default_factory=set)
    #: The run's tools listed again, once a batch (`_relist_file_arguments`):
    #: their file arguments and the systems the listing covered.
    _relisted: tuple[dict[str, Any], list[str]] | None = None

    async def skills(self, db: DbSession, agent: m.Agent, mark: str) -> list[LoadedSkill]:
        """The agent's assigned skills, loaded again when the agent moved to
        another department, or an assignment reaching it or an owner's
        confirmation holding them changed during the batch (`mark`, from
        `_live_state`): a skill unassigned or no longer confirmed mid-batch
        is not callable on the next call."""
        key = (agent.department_id, mark)
        if key != self.skills_key:
            self.assigned_skills = await load_assigned_skills(
                db, agent=agent, tenant_id=agent.tenant_id, pinned=self.pinned
            )
            self.skills_key = key
        return self.assigned_skills

    async def edition(
        self, db: DbSession, run: m.AgentRun, skills: Sequence[LoadedSkill]
    ) -> EditionOffer:
        """`edition_offer` for the run as it is now: its door, the names its
        own tools hold and its chat mode are the key."""
        door = await rights_chat_door(db, run)
        taken = frozenset(_taken_tool_names(dict(run.context), skills))
        mode = mode_from_context(run.context)
        key = (door, taken, mode.key if mode is not None else None)
        found = self._editions.get(key)
        if found is None:
            found = await edition_offer(run.tenant_id, door=door, taken=taken, chat_mode=mode)
            self._editions[key] = found
        return found

    async def guardrails(
        self, db: DbSession, agent: m.Agent, dept: m.Department | None
    ) -> GuardrailContext:
        """The agent's guardrail context under the frame as it is now."""
        key = _department_key(agent, dept)
        found = self._guardrails.get(key)
        if found is None:
            found = await _guardrails(db, agent=agent, pinned=self.pinned, dept=dept)
            self._guardrails[key] = found
        return found

    async def connections(
        self, db: DbSession, run: m.AgentRun, dept: m.Department | None
    ) -> list[m.McpConnection]:
        """Every system the run may reach (`mcp_gateway._connections`), by the
        department, its frame and the connections the run's context pins: the
        list a call is routed by. A routed row is read again for every call
        (`taken_up`)."""
        from oc8.api.mcp_gateway import _connections

        key = (
            dept.id if dept is not None else None,
            json.dumps(dept.frame if dept is not None else {}, sort_keys=True, default=str),
            json.dumps(run.context.get("mcp_connection_ids"), default=str),
            str(run.context.get("mcp_connection_id")),
        )
        found = self._connections.get(key)
        if found is None:
            found = await _connections(db, run, dept)
            self._connections[key] = found
            self._connected_when_listed |= {c.id for c in found if c.connected}
        return found

    async def still_reachable(self, db: DbSession, conn: m.McpConnection) -> bool:
        """Whether the routed row `conn` of the memoised list may still take a
        call, read as it is stored now: not when it was deleted, nor when it
        was listed connected and has been disconnected since, nor when
        consolidation retired it (`RETIRED_KEY`; listing skips such a row,
        `not_retired`). Listing it again would have left it out
        (`department_connections` lists connected rows only); a row listed
        unconnected (an integration's materialised row) keeps the listing's
        verdict. Leaves `conn` as it is: a call checked on it may be waiting
        to be sent."""
        from oc8.connections.tool_connection import RETIRED_KEY

        row = m.McpConnection
        stored = (
            await db.execute(select(row.config, row.connected).where(row.id == conn.id))
        ).one_or_none()
        if stored is None or (isinstance(stored.config, dict) and RETIRED_KEY in stored.config):
            return False
        return stored.connected or conn.id not in self._connected_when_listed

    async def taken_up(self, db: DbSession, conn: m.McpConnection) -> bool:
        """`still_reachable`, before anything is checked for a call on `conn`:
        which is then the row as stored now, and stays so until it is sent."""
        if not await self.still_reachable(db, conn):
            return False
        return await db.get(m.McpConnection, conn.id, populate_existing=True) is not None

    async def relisted(
        self,
        db: DbSession,
        *,
        run: m.AgentRun,
        dept: m.Department | None,
        conn: m.McpConnection,
    ) -> tuple[dict[str, Any], list[str]] | None:
        """Where the run's tools take a file, listed again at most once a
        batch; None when `conn` was not covered by that listing."""
        if self._relisted is None:
            self._relisted = await _relist_file_arguments(
                db, run=run, dept=dept, pinned=self.pinned
            )
        return _covering(self._relisted, conn)


async def _tools_batch(
    db: DbSession, run: m.AgentRun, agent: m.Agent, skills_mark: str
) -> _ToolsBatch:
    """The batch context of one /tools (or /tool) request, built once after
    the token, run and tenant checks. `skills_mark`: `_live_state`'s."""
    pinned = await resolve_version(db, run, agent)
    skills = await load_assigned_skills(db, agent=agent, tenant_id=run.tenant_id, pinned=pinned)
    return _ToolsBatch(
        pinned=pinned,
        assigned_skills=skills,
        skills_key=(agent.department_id, skills_mark),
    )


#: The run-context keys a dispatch edits in place, below the top level of its
#: shallow copy (`ctx = dict(run.context)`): only these need a deep copy in
#: the snapshot the write-back compares against.
#:
#: - "stepTimings": the open step record is the stored one
#:   (`ctx.setdefault`); `note_tools` and `finish_step` edit it.
#: - "transcript": the list is copied, but its messages are not; the call's
#:   own entry in the model's message gets its pinned, stripped arguments.
#:
#: Every other key a dispatch changes is assigned a new value at the top
#: level (`harness` by `HarnessState.store`, which writes a fresh dict from
#: a state that copied every container it kept).
_EDITED_IN_PLACE: frozenset[str] = frozenset({"stepTimings", "transcript"})


def _context_snapshot(ctx: Mapping[str, Any]) -> dict[str, Any]:
    """What a dispatch started from, for its write-back: a shallow copy, deep
    only for the keys a dispatch edits in place (`_EDITED_IN_PLACE`).
    Equivalent to a deep copy of the whole context for the write-back's
    comparison, without copying a long transcript's siblings."""
    snapshot = dict(ctx)
    for key in _EDITED_IN_PLACE:
        if key in snapshot:
            snapshot[key] = copy.deepcopy(snapshot[key])
    return snapshot


def _read_parallel_limit() -> int:
    """The hard ceiling on the leading reads one step starts at once:
    `mcp_limit_max`. The pool's adaptive limit per identity is what binds
    below it -- the far system decides how many really run together."""
    return get_settings().mcp_limit_max


@dataclass
class _PrefetchedRead:
    """One leading read, run before its turn in the sequential dispatch."""

    text: str
    error: ToolError | None
    duration_ms: int
    kept: list[KeptFile]
    #: Where the call's time went in the pool (session, call, limit,
    #: throttling and retries).
    timing: CallTiming
    #: The batch's one access decision and launch environment, in ms: shared
    #: by every read of the batch.
    access_ms: int
    #: The login it ran on.
    login: uuid.UUID
    #: How many reads the batch prefetched.
    reads: int = 1
    #: From the prefetch's start to this read's end, in ms: what its access
    #: share, session and call leave of it (the pre-pass guards, its wait for
    #: a free slot) is its `prepare` (`PhaseClock.add_prefetched`).
    wall_ms: int = 0
    #: Set when its dispatch used its result: the files it kept are the
    #: result's. Otherwise (denied at its turn, never dispatched) they are
    #: forgotten (`_forget_unused`).
    handed_on: bool = False

    @property
    def access_share_ms(self) -> int:
        """This read's equal share of the batch's `access_ms`."""
        return self.access_ms // max(1, self.reads)


async def _precompute_leading_reads(
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conn: m.McpConnection | None,
    batch: _ToolsBatch,
    db: DbSession,
    calls: list[ToolBody],
) -> dict[str, _PrefetchedRead]:
    """MCP results for a leading run of read-tier calls, keyed by call id.

    Eligible: B0 ALLOW, tier read, not a control tool, not outward. Writes
    and anything after the first break stay on the sequential path, in order.

    Not gated on the model's `parallel_tool_calls` cap, unlike the
    in-process engine. That cap says whether a model is ASKED to batch its
    calls (the prompt) and how /step annotates them; once a turn holds
    several reads, running them at once changes nothing the model sees --
    results come back in call order -- and the pool bounds what reaches the
    far system. The engine keeps the gate: it runs a turn's calls on one
    unpooled session. No shipped model config declares the cap, so gating
    here kept every batch of reads serial on one session.

    The reads really overlap: each runs on a session of the run's identity,
    as many at once as the pool's adaptive limit for that identity allows
    (up to `_read_parallel_limit`), several on one session when the capa
    declares `concurrent_calls`. An OAuth connection takes part like any
    other: its token is resolved before the pool key is built, so a session
    is pooled under the token it was started with.
    """
    prefetch_started = time.monotonic()
    ctx = run.context if isinstance(run.context, dict) else {}
    routed_systems: list[m.McpConnection] = []
    if len(calls) >= 2 and isinstance(ctx.get("tool_routes"), dict):
        # Every call is resolved below exactly as its dispatch resolves it.
        routed_systems = await batch.connections(db, run, dept)
    #: The batch's system came from the routes: a call they do not resolve
    #: has no system at dispatch, so it is never prefetched on this one.
    via_routes = False
    if conn is None and routed_systems:
        # A consolidated tenant: the run has no primary connection, every
        # system is a shared row reached through `tool_routes`. The batch's
        # system is the first call's, resolved as its dispatch resolves it.
        routed = _routed_connection(routed_systems, ctx, calls[0].name)
        if routed is None or not await batch.taken_up(db, routed[0]):
            return {}
        conn = routed[0]
        via_routes = True
    if conn is None or len(calls) < 2 or await lost_a_connection(db, ctx):
        return {}
    if is_rehearsal(run):
        # A rehearsal runs a call only once the rehearsal module allowed it,
        # which happens per call in `_dispatch_one_tool`.
        return {}
    cfg = _mcp_params(conn)

    frame = dept.frame if dept is not None else {}
    scopes = _manifest_scopes(conn)
    value_spec = cfg.get("value_spec") if isinstance(cfg.get("value_spec"), dict) else None
    guardrail_attribute_specs = _manifest_guardrail_attributes(conn)
    focus_spec = cfg.get("focus_spec") if isinstance(cfg.get("focus_spec"), dict) else None
    outward_tools = cfg.get("outward_tools") if isinstance(cfg.get("outward_tools"), list) else None
    # Loaded by `_tools_batch` from the same live read as `agent`.
    assigned_skills = batch.assigned_skills
    skill_tool_names = frozenset(s.tool_name for s in assigned_skills)
    active_ids = {str(s) for s in ctx.get("active_skill_ids", [])}
    active_skills = [s for s in assigned_skills if str(s.skill_version_id) in active_ids]
    schemas = ctx.get("tool_schemas", [])
    guardrails = await batch.guardrails(db, agent, dept)
    #: (call, the name its dispatch sends it under, its stripped arguments).
    leading: list[tuple[ToolBody, str, dict[str, Any]]] = []
    checks: list[DataCheck] = []
    for call in calls:
        if call.local_result is not None:
            break
        if (
            call.name in CONTROL_TOOL_NAMES
            or call.name in skill_tool_names
            or registered_edition_tool(call.name) is not None
        ):
            break
        # Prefetched only where its dispatch would send it: on this very
        # row, under the name it would send. Dispatch resolves a call by its
        # route (`_routed_connection`) and, when none resolves, falls back to
        # the run's primary connection -- which a routed batch does not have.
        real = call.name
        routes = ctx.get("tool_routes")
        if isinstance(routes, dict):
            pair = routes.get(call.name)
            if isinstance(pair, list) and len(pair) == 2 and str(pair[0]) != conn.name:
                # Another system's call: sequential dispatch routes it.
                break
            resolved = _routed_connection(routed_systems, ctx, call.name)
            if resolved is None:
                if via_routes or _route_of(ctx, call.name) is not None:
                    # No system at dispatch: no route (or a malformed one), or
                    # one to a system the run can no longer find.
                    break
            elif resolved[0].id != conn.id:
                # Another row of that name: sequential dispatch routes it.
                break
            elif not await batch.still_reachable(db, resolved[0]):
                # Gone since the batch listed it: dispatch refuses it.
                break
            else:
                # Decided and sent under the name dispatch sends it under
                # (a qualified `odoo__search_records` runs as `search_records`).
                real = resolved[1]
        renamed = real != call.name
        if renamed and real in CONTROL_TOOL_NAMES:
            break
        tc = ToolCall(id=call.id, name=real, arguments=dict(call.arguments))
        stripped, _justification = strip_justification(tc.arguments)
        pre_tier = _call_tier(
            ToolCall(id=call.id, name=real, arguments=stripped),
            advertised=call.name,
            renamed=renamed,
            conn=conn,
            schemas=schemas,
        )
        if guardrail_lookup.planned_reads(
            guardrails,
            connection=conn.name,
            tool=tc.name,
            tier=pre_tier,
            right=required_right(tc.name, scopes),
            arguments=tc.arguments,
            config=cfg,
        ):
            # A call whose rules read a record is never prefetched: its
            # lookup runs in `_dispatch_one_tool`.
            break
        # No lookup in a pre-pass: record fields are doubt.
        pre_decision = _authorize(
            agent,
            tc,
            frame=frame,
            guardrails=guardrails,
            tier=pre_tier,
            input_schema=_input_schema(schemas, call.name),
            skill_tool_names=skill_tool_names,
            delegation_depth=int(ctx.get("delegation_depth", 0)),
            skill_thresholds=_skill_guard(active_skills, value_spec)[0],
            connection_key=conn.name,
            tool_scopes=scopes,
            value_spec=_skill_guard(active_skills, value_spec)[1],
            guardrail_attribute_specs=guardrail_attribute_specs,
            recipient_fields=_declared_recipient_fields(conn.config if conn is not None else None),
            # Prefetched from the tool server before /tools decides: a call the
            # mode withholds (/ask) must break the batch, never be fetched.
            chat_mode=mode_from_context(ctx),
            routed=renamed,
            # The run's pinned values, as dispatch passes them: never the
            # live agent row's draft.
            narrowing=batch.pinned["narrowing"] or {},
            is_team_lead=bool(batch.pinned["is_team_lead"]),
            config=cfg,
        )
        if pre_decision.effect is not Effect.ALLOW:
            break
        if pre_tier != "read":
            break
        skip = cfg.get("outward_skip_spec") if isinstance(cfg, dict) else None
        if outward_target(real, stripped, focus_spec, outward_tools, skip_spec=skip) is not None:
            break
        if guardrail_runtime.usage_limits(
            guardrails,
            connection=conn.name,
            tool=real,
            tier=pre_tier,
            right=required_right(real, scopes),
            config=cfg,
            arguments=stripped,
        ):
            # Counted at dispatch, one call at a time: a prefetched call would
            # run before its count.
            break
        data_check = await check_data(
            db, run=run, agent=agent, conn=conn, tool=real, arguments=stripped
        )
        if data_check.refusal is not None:
            # Refused at its dispatch, which checks again.
            break
        checks.append(data_check)
        leading.append((call, real, stripped))
    if len(leading) < 2:
        return {}
    # Noted before any of them is sent: a file one returns is kept at once.
    for data_check in checks:
        noted = await apply_check(
            db, run=run, conn=conn, decision=Decision(Effect.ALLOW, ""), check=data_check, ctx=ctx
        )
        if noted.effect is not Effect.ALLOW:
            return {}  # refused at its dispatch, which notes again
    await store_notes(db, run)

    access_started = time.perf_counter()
    try:
        tools = ",".join(sorted({real for _call, real, _args in leading}))
        # The live context: a call to action this clears stays cleared.
        launch = await _mcp_env(conn, db, run, tool=tools, ctx=ctx)
    except ConnectionRequired:
        # A missing account: per-call dispatch fails each call with the reason.
        return {}
    if not all(check.covers(launch.identity.login) for check in checks):
        return {}  # changed since: per-call dispatch decides
    access_ms = int((time.perf_counter() - access_started) * 1000)
    pool = pool_launch(conn, launch)
    sem = asyncio.Semaphore(_read_parallel_limit())

    async def _one(
        call: ToolBody, real: str, arguments: dict[str, Any]
    ) -> tuple[str, _PrefetchedRead | None]:
        async with sem:
            started = dt.datetime.now(dt.UTC)
            timing = CallTiming()
            # Each call its own collector: the calls run as concurrent tasks.
            kept: list[KeptFile] = []
            try:
                with collect_kept_files() as kept:
                    text = await mcp_pool.call(
                        conn.id,
                        tool=real,
                        arguments=arguments,
                        files=RunFiles.of(run),
                        timing=timing,
                        # Leading reads only: retried when throttled.
                        read=True,
                        system=conn.name,
                        **pool,
                    )
                error = None
            except ElicitationNeeded:
                # Not prefetched: it asks its question at its own turn. The
                # reads that finished are kept, never sent again.
                return call.id, None
            except Exception as exc:
                error = classify_exception(
                    exc,
                    duration_s=(dt.datetime.now(dt.UTC) - started).total_seconds(),
                )
                text = f"ERROR: {exc}"
            duration_ms = int((dt.datetime.now(dt.UTC) - started).total_seconds() * 1000)
            return call.id, _PrefetchedRead(
                text,
                error,
                duration_ms,
                kept,
                timing,
                access_ms,
                login_key(conn, launch.identity.login),
                reads=len(leading),
                wall_ms=int((time.monotonic() - prefetch_started) * 1000),
            )

    rows = await asyncio.gather(*(_one(call, real, args) for call, real, args in leading))
    return {call_id: read for call_id, read in rows if read is not None}


async def _forget_unused(files: RunFiles, reads: Iterable[_PrefetchedRead | None]) -> None:
    """Delete the files of prefetched reads whose results nobody used."""
    ids = [
        kept.file_id
        for read in reads
        if read is not None and not read.handed_on
        for kept in read.kept
    ]
    if ids:
        await files.forget(ids)


@router.post(
    "/internal/agent/{run_id}/tool",
    response_model=ToolResult,
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def tool(
    run_id: uuid.UUID,
    body: ToolBody,
    db: DbSession,
    principal: CurrentPrincipal,
) -> ToolResult:
    run = await _isolated_run_for_token(run_id, db, principal)
    if not await tenant_may_run(run.tenant_id):
        raise TenantInactive(run.tenant_id)
    # The call's span starts here: its live state and the batch are its
    # `prepare` phase.
    started = time.monotonic()
    agent, dept, conn, skills_mark = await _live_state(db, run)
    return await _dispatch_one_tool(
        run=run,
        agent=agent,
        dept=dept,
        conn=conn,
        skills_mark=skills_mark,
        batch=await _tools_batch(db, run, agent, skills_mark),
        body=body,
        db=db,
        principal=principal,
        started=started,
    )


@router.post(
    "/internal/agent/{run_id}/tools",
    response_model=ToolsResult,
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def tools(
    run_id: uuid.UUID,
    body: ToolsBody,
    db: DbSession,
    principal: CurrentPrincipal,
) -> ToolsResult:
    run = await _isolated_run_for_token(run_id, db, principal)
    if not body.calls:
        return ToolsResult(results=[])
    if not await tenant_may_run(run.tenant_id):
        raise TenantInactive(run.tenant_id)
    agent, dept, conn, skills_mark = await _live_state(db, run)
    # The first call's span starts here: building the batch and pinning its
    # files are that call's `prepare` phase.
    batch_started = time.monotonic()
    # Built once: what cannot change a gate verdict while its key holds.
    batch = await _tools_batch(db, run, agent, skills_mark)
    # Files named by name pinned before the leading reads run; a call whose
    # name names no file is left as it is and refused by its own dispatch.
    for call in body.calls:
        call.arguments, _ = await _pin_call_files(db, run, run.context, call.name, call.arguments)
    prefetch_started = time.monotonic()
    try:
        prepared = await _precompute_leading_reads(
            run=run, agent=agent, dept=dept, conn=conn, batch=batch, db=db, calls=body.calls
        )
    except ElicitationNeeded:
        prepared = {}
    # The prefetched reads' own time is added to each read's phases: left
    # out of the first call's span, so it is not counted twice.
    first_started = batch_started + (time.monotonic() - prefetch_started if prepared else 0.0)
    # The names /workspace/input holds, and those this batch hands out (a
    # fetched file never takes the name of one already there), and the bytes
    # the whole batch may hand out.
    placement = _Placement.of(body.workspace_input)
    results: list[ToolResult] = []
    # Taken now: a failed dispatch may leave `run` unreadable.
    run_files = RunFiles.of(run)
    try:
        for index, call in enumerate(body.calls):
            call_started = first_started if index == 0 else time.monotonic()
            # Reload run/context after each dispatch so ledger/transcript commits
            # from the previous tool are visible (matches N sequential /tool POSTs).
            # _dispatch_one_tool commits, which drops the SET LOCAL tenant GUC — rebind
            # before refresh or RLS casts the empty setting and aborts on uuid "".
            await db.execute(
                text("SELECT set_config('app.tenant_id', :tid, true)"),
                {"tid": str(run.tenant_id)},
            )
            await db.refresh(run)
            # Live for every call: the frame, the agent's department and the
            # bound connection a call before may have seen change.
            agent, dept, conn, skills_mark = await _live_state(db, run)
            precomputed = prepared.pop(call.id, None)
            try:
                result = await _dispatch_one_tool(
                    run=run,
                    agent=agent,
                    dept=dept,
                    conn=conn,
                    skills_mark=skills_mark,
                    batch=batch,
                    body=call,
                    db=db,
                    principal=principal,
                    precomputed=precomputed,
                    placement=placement,
                    started=call_started,
                )
            finally:
                # A prefetched read denied at its turn: the files it kept go
                # before the next call could pin one by its name.
                await _forget_unused(run_files, [precomputed])
            results.append(result)
            if result.status in ("waiting_for_approval", "waiting_for_input"):
                break
    finally:
        # The reads the batch never dispatched (it stopped at a question).
        await _forget_unused(run_files, prepared.values())
    return ToolsResult(results=results)


class StoredWorkspaceFile(BaseModel):
    """A file of the run's workspace, kept as a file of the run: the id the
    shell passes in place of its path."""

    file_id: str
    name: str
    size: int
    mime_type: str


#: Where the files a shell hands over live in its container.
_WORKSPACE_PATH = "/workspace/"
_MAX_NAME_CHARS = 255
#: The multipart envelope around a handed-back file: boundaries, headers and
#: the `path` field.
_MAX_UPLOAD_ENVELOPE_BYTES = 64 * 1024
_MAX_UPLOAD_BODY_BYTES = MAX_ATTACHMENT_BYTES + _MAX_UPLOAD_ENVELOPE_BYTES


def _workspace_file_name(path: str) -> str:
    """The name a file at `path` is kept under: its last part, cleaned as a
    kept file's name is (`run_files.safe_name`), for a path that stays inside
    the workspace and names a file."""
    normalized = posixpath.normpath(path)
    if not path.startswith(_WORKSPACE_PATH) or not normalized.startswith(_WORKSPACE_PATH):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"{path!r} is not a file under {_WORKSPACE_PATH}"
        )
    name = safe_name(posixpath.basename(normalized))[:_MAX_NAME_CHARS]
    if not name.strip("._ "):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{path!r} names no file")
    return name


def _upload_too_large() -> HTTPException:
    return HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        f"file exceeds the {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit",
    )


async def _workspace_upload(request: Request) -> tuple[str, bytes]:
    """`(path, content)` of a handed-back file, parsed from its
    `multipart/form-data` body as it arrives (the pattern of
    `chat_audio._form_parts`). Refused (413) as soon as it passes the cap: the
    declared length before a byte is read, the bytes read while reading."""
    kind, options = parse_options_header(request.headers.get("content-type", ""))
    boundary = options.get(b"boundary")
    if kind != b"multipart/form-data" or not boundary:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "expected multipart/form-data with a file"
        )
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > _MAX_UPLOAD_BODY_BYTES:
        raise _upload_too_large()
    parts: list[tuple[dict[bytes, bytes], bytearray]] = []
    header_field = bytearray()
    header_value = bytearray()

    def on_part_begin() -> None:
        parts.append(({}, bytearray()))

    def on_part_data(data: bytes, start: int, end: int) -> None:
        body = parts[-1][1]
        body.extend(data[start:end])
        if len(body) > MAX_ATTACHMENT_BYTES:
            raise _upload_too_large()

    def on_header_field(data: bytes, start: int, end: int) -> None:
        header_field.extend(data[start:end])

    def on_header_value(data: bytes, start: int, end: int) -> None:
        header_value.extend(data[start:end])

    def on_header_end() -> None:
        parts[-1][0][bytes(header_field).lower()] = bytes(header_value)
        header_field.clear()
        header_value.clear()

    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": on_part_begin,
            "on_part_data": on_part_data,
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
        },
    )
    read = 0
    try:
        async for chunk in request.stream():
            read += len(chunk)
            if read > _MAX_UPLOAD_BODY_BYTES:
                raise _upload_too_large()
            parser.write(chunk)
        parser.finalize()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "the upload is not valid multipart/form-data"
        ) from exc
    named: dict[str, bytearray] = {}
    for headers, body in parts:
        _disposition, params = parse_options_header(headers.get(b"content-disposition", b""))
        named.setdefault(params.get(b"name", b"").decode("utf-8", "replace"), body)
    path, content = named.get("path"), named.get("content")
    if path is None or content is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "`path` and `content` are required"
        )
    return path.decode("utf-8", "replace").strip(), bytes(content)


@router.post(
    "/internal/agent/{run_id}/files",
    response_model=StoredWorkspaceFile,
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def put_workspace_file(
    run_id: uuid.UUID,
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> StoredWorkspaceFile:
    """Keep a file of the run's workspace as a file of the run.

    The shell posts it (multipart: `path`, `content`) before a tool call that
    names its path in a file argument and passes the returned id instead, so
    the call -- and an approval held on it -- names exactly these bytes: a
    newer file written under the same name later is another file with
    another id. The same bytes under the same name come back as the file
    already kept. The type is the one the name gives (`content_type_for`),
    under the same size cap and type allowlist as every other run file; and
    one run hands back at most `run_workspace_files_max_count` files and
    `run_workspace_files_max_bytes` bytes this way."""
    run = await _isolated_run_for_token(run_id, db, principal)
    if RunState(run.state) in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"the run has ended ({run.state})")
    if not await tenant_may_run(run.tenant_id):
        raise TenantInactive(run.tenant_id)
    path, raw = await _workspace_upload(request)
    name = _workspace_file_name(path)
    content_type = content_type_for(name)
    digest = hashlib.sha256(raw).hexdigest()
    # The run's row, locked: two hand-backs at once are counted (and matched)
    # one after the other.
    context = (
        await db.execute(
            select(m.AgentRun.context).where(m.AgentRun.id == run.id).with_for_update()
        )
    ).scalar_one()
    handed = [
        entry for entry in ((context or {}).get("workspace_files") or []) if isinstance(entry, dict)
    ]
    for entry in handed:
        if entry.get("sha256") == digest and entry.get("name") == name:
            kept = await db.get(m.FileAttachment, uuid.UUID(str(entry.get("file_id"))))
            if (
                kept is not None
                and kept.owner_type == "agent_run"
                and kept.owner_id == run.id
                and kept.tenant_id == run.tenant_id
            ):
                return StoredWorkspaceFile(
                    file_id=str(kept.id),
                    name=kept.filename,
                    size=kept.size_bytes,
                    mime_type=kept.content_type,
                )
    settings = get_settings()
    total = sum(int(entry.get("size") or 0) for entry in handed)
    if len(handed) >= settings.run_workspace_files_max_count:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"this run has handed back {len(handed)} files, the most one run may; pass the "
            "file id of a file already handed back",
        )
    if total + len(raw) > settings.run_workspace_files_max_bytes:
        limit_mb = settings.run_workspace_files_max_bytes // (1024 * 1024)
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"this run may hand back at most {limit_mb} MB of files; this one goes over",
        )
    try:
        row = await store_attachment_bytes(
            db,
            tenant_id=run.tenant_id,
            owner_type="agent_run",
            owner_id=run.id,
            filename=name,
            raw=raw,
            content_type=content_type,
        )
    except AttachmentTooLarge as exc:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, str(exc)) from exc
    except UnsupportedContentType as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
    await append_workspace_file(
        db, run, {"sha256": digest, "name": name, "file_id": str(row.id), "size": len(raw)}
    )
    stored = StoredWorkspaceFile(
        file_id=str(row.id), name=row.filename, size=row.size_bytes, mime_type=row.content_type
    )
    await db.commit()
    return stored


def _file_arguments_of(schemas: Sequence[Any]) -> dict[str, Any]:
    """Where each listed tool takes a file, by the name the model sees it
    under: the record `_call_file_paths` reads."""
    return {
        str(raw["name"]): raw["file_arguments"]
        for raw in schemas
        if isinstance(raw, dict) and raw.get("name") and raw.get("file_arguments")
    }


def _call_file_paths(
    ctx: Mapping[str, Any], advertised: str, connection: str | None = None
) -> list[FilePath] | None:
    """Where the tool the model called as `advertised` takes a run file --
    None when that is not known (no record, or one that did not cover
    `connection`), which is not "takes no file" (the tool gateway's rule)."""
    from oc8.api.mcp_gateway import _remembered_file_paths

    return _remembered_file_paths(ctx, advertised, connection)


def _unknown_files_refusal(
    ctx: Mapping[str, Any], advertised: str, conn: m.McpConnection | None
) -> str | None:
    """The refusal of a call to `conn` whose file arguments are still unknown
    once listed again, for a call that would be held or run on an approval:
    an approval must name a file id, never a name. A call that runs at once
    has its files resolved, and their reach checked, as it is sent."""
    if conn is None or _call_file_paths(ctx, advertised, conn.name) is not None:
        return None
    from oc8.api.mcp_gateway import _unknown_file_arguments

    return _unknown_file_arguments(advertised)


async def _know_file_arguments(
    db: DbSession,
    *,
    run: m.AgentRun,
    dept: m.Department | None,
    pinned: Mapping[str, Any],
    conn: m.McpConnection,
    ctx: dict[str, Any],
    advertised: str,
    batch: _ToolsBatch | None = None,
) -> None:
    """For a run listed before file references, list where its tools take a
    file again into `ctx` (kept by the caller's write-back), so a file named by
    its name is pinned and checked like any other run's. Left unknown when
    `conn` cannot be listed: a strict pin then refuses the call.

    `batch`: a /tools batch lists at most once for all its calls."""
    if _call_file_paths(ctx, advertised, conn.name) is not None:
        return
    if batch is not None:
        relisted = await batch.relisted(db, run=run, dept=dept, conn=conn)
    else:
        relisted = _covering(
            await _relist_file_arguments(db, run=run, dept=dept, pinned=pinned), conn
        )
    if relisted is not None:
        ctx["tool_file_arguments"], ctx["tool_file_connections"] = relisted


def _covering(
    listed: tuple[dict[str, Any], list[str]], conn: m.McpConnection
) -> tuple[dict[str, Any], list[str]] | None:
    """`listed` when it covers `conn`, the called tool's own system; None
    when `conn` could not be listed this time either."""
    return listed if conn.name in listed[1] else None


async def _relist_file_arguments(
    db: DbSession,
    *,
    run: m.AgentRun,
    dept: m.Department | None,
    pinned: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Where the run's tools take a file, and the systems that covers, listed
    again for a run whose record does not cover the called tool's system."""
    from oc8.api.mcp_gateway import _connections, listed_connections

    conns = await _connections(db, run, dept)
    prepared = await _prepare_connection_tools(db, run=run, dept=dept, conns=conns, pinned=pinned)
    schemas, routes, _unavailable, _resources, _prompts = await _list_connection_tools(prepared)
    return _file_arguments_of(schemas), listed_connections(routes)


async def _pin_call_files(
    db: DbSession,
    run: m.AgentRun,
    ctx: Mapping[str, Any],
    advertised: str,
    arguments: dict[str, Any],
    *,
    strict: bool = False,
    connection: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    """`arguments` with every file named by its name pinned to its id
    (`pin_file_arguments`), and the refusal when a name names no file or
    several; the arguments are then left as they were.

    `strict` (a call about to be decided): every file reference must then
    resolve to a file this run may use (`refuse_unresolved_files`) -- a
    workspace path the shell did not hand over, or another run's id, is
    refused here rather than held and failed after approval. Lenient
    before the shell has handed its paths over (`/step`)."""
    paths = _call_file_paths(ctx, advertised, connection)
    if not paths:
        # Unknown (None) even after listing again: the caller refuses a call
        # that would be held or run on an approval (`_unknown_files_refusal`).
        return arguments, None
    files = RunFiles.of(run)
    try:
        if strict:
            pinned = await pin_and_check_file_arguments(arguments, paths, files)
            await inherit_from_files(db, run, file_ids_of(pinned, paths))
            return pinned, None
        return await pin_file_arguments(arguments, paths, files), None
    except FileReferenceError as exc:
        return arguments, str(exc)


async def _dispatch_one_tool(
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conn: m.McpConnection | None,
    skills_mark: str,
    batch: _ToolsBatch,
    body: ToolBody,
    db: DbSession,
    principal: CurrentPrincipal,
    precomputed: _PrefetchedRead | None = None,
    placement: _Placement | None = None,
    started: float | None = None,
) -> ToolResult:
    """Run one tool call of a /tool or /tools request.

    `started` (on `time.monotonic`): when the call's span began, before its
    live state or the batch it opens was read; the live log's phases and
    `durationMs` cover it from there (`call_phases`).

    `agent`, `dept` and `conn` are read afresh for this call
    (`_live_state`); what `batch` holds is built once for the request.

    Its clarification call is billed to a person resolved here, per dispatch
    and only when that call runs: most dispatches bill nothing, so a lookup
    for the whole batch up front would cost every batch for the rare one."""
    clock = PhaseClock(started=started)
    tc = ToolCall(id=body.id, name=body.name, arguments=body.arguments)
    pinned = batch.pinned
    routed = _routed_connection(await batch.connections(db, run, dept), dict(run.context), tc.name)
    #: The model named a connection's tool by a name the route rewrote
    #: (`<connection>.ask_user` -> `ask_user`). It is that connection's tool even when
    #: the real name matches a core one: it is decided by the frame, never by
    #: the core tool's allowance, and it goes to the connection's server, never
    #: to the core implementation of the same name.
    renamed = False
    #: Set when a connection offered the tool and that cannot be found any
    #: more, or was deleted or disconnected since the batch listed it: the
    #: call is refused, never sent to it nor to the run's own connection.
    unreachable: str | None = None
    #: The tool as its own system names it, which is how a decision names it.
    called = tc.name
    if routed is not None:
        conn, real_tool = routed
        if real_tool != tc.name:
            tc = ToolCall(id=tc.id, name=real_tool, arguments=tc.arguments)
            renamed = True
        called = real_tool
        if not await batch.taken_up(db, conn):
            unreachable = no_access_text()

    assigned_skills = await batch.skills(db, agent, skills_mark)
    skill_tool_names = frozenset(s.tool_name for s in assigned_skills)
    if (
        routed is None
        and (lost := _route_of(run.context, tc.name)) is not None
        and tc.name not in CONTROL_TOOL_NAMES
        and tc.name not in skill_tool_names
    ):
        conn, unreachable, called = None, no_access_text(), lost[1]
    # Keyed per call on the run as it is now, exactly as the /step that
    # offered the tools computed it: a call is checked against what this leg
    # offered.
    edition = await batch.edition(db, run, assigned_skills)
    # Never an edition call through a connection's route, and never the core
    # tool (or a skill) of the same name when the route renamed the call.
    is_edition_call = routed is None and unreachable is None and edition.claims(tc.name)
    is_control_call = is_edition_call or (
        not renamed and (tc.name in CONTROL_TOOL_NAMES or tc.name in skill_tool_names)
    )
    # A core-owned tool (remember/ask/delegate/invoke a skill) is executed by the
    # control plane itself and needs no MCP connection. Requiring one here made
    # every one of them unusable on a run without a connection.
    if (
        routed is None
        and unreachable is None
        and not is_control_call
        and await lost_a_connection(db, run.context)
    ):
        # No route names it, and a system it may have been meant for is gone:
        # it does not go to the run's own connection.
        conn, unreachable = None, no_access_text()
    if conn is None and not is_control_call and unreachable is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "no tool connection bound to this run")

    frame = dept.frame if dept is not None else {}
    cfg = _mcp_params(conn) if conn is not None else {}
    value_spec = cfg.get("value_spec") if isinstance(cfg.get("value_spec"), dict) else None
    guardrail_attribute_specs = _manifest_guardrail_attributes(conn)
    focus_spec = cfg.get("focus_spec") if isinstance(cfg.get("focus_spec"), dict) else None
    outward_tools = cfg.get("outward_tools") if isinstance(cfg.get("outward_tools"), list) else None

    async def _link_ctx() -> LinkContext | None:
        return await _link_ctx_for(conn, db, run, ctx)

    async def _record_url() -> str | None:
        # The address of the record this call names, so the live log, the
        # task card and a held approval can open it.
        ident = the_record(record_identities(tc.name, tc.arguments, focus_spec, cfg))
        if ident is None:
            return None
        return link_for(await _link_ctx(), entity=ident[0], ref=ident[1], args=tc.arguments)

    scopes = _manifest_scopes(conn)
    ctx = dict(run.context)
    # What this request started from, deep where ctx is edited in place
    # (`_EDITED_IN_PLACE`). The write-back below sends only what the request
    # itself changed, so a key a tool merges meanwhile (suggestions, parts,
    # ...) survives it.
    ctx_before = _context_snapshot(ctx)
    harness = Harness.from_run_context(ctx)
    harness.state.step_no = int(ctx.get("steps", 0))

    active_ids = {str(s) for s in run.context.get("active_skill_ids", [])}
    active_skills = [s for s in assigned_skills if str(s.skill_version_id) in active_ids]
    skill_thresholds, call_value_spec = _skill_guard(active_skills, value_spec)

    # A file argument naming a file by its name is pinned to that file's id
    # before anything is decided: the decision, a held approval and the
    # transcript name one file, never "whatever carries this name later".
    if not is_control_call and conn is not None:
        await _know_file_arguments(
            db,
            run=run,
            dept=dept,
            pinned=pinned,
            conn=conn,
            ctx=ctx,
            advertised=body.name,
            batch=batch,
        )
    pinned_arguments, file_refusal = await _pin_call_files(
        db,
        run,
        ctx,
        body.name,
        tc.arguments,
        strict=not is_control_call,
        connection=conn.name if conn is not None and not is_control_call else None,
    )
    tc = ToolCall(id=tc.id, name=tc.name, arguments=pinned_arguments)
    clock.mark("prepare")

    guardrails = await batch.guardrails(db, agent, dept)
    # Tiered as the B gate tiers it, so the rules judge the tier a held
    # call's card stores.
    call_tier = _call_tier(
        tc, advertised=body.name, renamed=renamed, conn=conn, schemas=ctx.get("tool_schemas", [])
    )
    # May the call's data reach whoever asked: checked before anything is read
    # for it, applied to the decision below. Judged on what would be sent.
    # A call approved with a decider's own words is judged as it was asked.
    decisions = await live_decisions(
        db, context=run.context, tenant_id=run.tenant_id, task_id=run.task_id
    )
    sent = strip_justification(tc.arguments)[0]
    # The call on ITS system: the route replaced the advertised name with the
    # tool's own, which another system may offer too.
    this_call = call_target(
        ctx,
        connection_id=conn.id if conn is not None else None,
        core=is_control_call,
        tool=called,
        systems=[c.name for c in await batch.connections(db, run, dept)],
        core_names=CONTROL_TOOL_NAMES,
    ).call(_call_sig(ToolCall(id=tc.id, name=called, arguments=sent)))
    asked = runs_as_asked(decisions, this_call)
    with as_asked(run, asked):
        data_check = (
            await check_data(db, run=run, agent=agent, conn=conn, tool=tc.name, arguments=sent)
            if conn is not None and not is_control_call and unreachable is None
            else DataCheck()
        )
    # A connection's own call reads the record its rules compare first, on
    # the (file-pinned) arguments decided below.
    record_values = (
        await _record_values(
            db,
            run=run,
            agent=agent,
            conn=conn,
            ctx=ctx,
            tool=tc.name,
            arguments=tc.arguments,
            tier=call_tier,
            value_spec=call_value_spec,
            guardrails=guardrails,
            data_check=data_check,
            asked=asked,
        )
        if not is_control_call and file_refusal is None and unreachable is None
        else NO_RECORD_VALUES
    )
    decision = _authorize(
        agent,
        tc,
        frame=frame,
        guardrails=guardrails,
        tier=call_tier,
        input_schema=_input_schema(ctx.get("tool_schemas", []), body.name),
        # Both were missing on this path. Without skill_tool_names an assigned
        # skill tool falls through to the frame check and is denied; without
        # delegation_depth the §7 cap always compared against 0, so a delegation
        # chain could run past MAX_DELEGATION_DEPTH.
        skill_tool_names=skill_tool_names,
        delegation_depth=int(run.context.get("delegation_depth", 0)),
        skill_thresholds=skill_thresholds,
        connection_key=conn.name if conn is not None else None,
        tool_scopes=scopes,
        # The active skills' metrics merged in (`_skill_guard`), as the engine does.
        value_spec=call_value_spec,
        narrowing=pinned["narrowing"] or {},
        is_team_lead=bool(pinned["is_team_lead"]),
        guardrail_attribute_specs=guardrail_attribute_specs,
        recipient_fields=_declared_recipient_fields(conn.config if conn is not None else None),
        chat_mode=mode_from_context(run.context),
        edition_offer=edition,
        routed=renamed,
        record_values=record_values,
        config=cfg,
    )
    if file_refusal is not None and decision.effect is not Effect.DENY:
        # Refused before it is held: an approval of a call that cannot run
        # would only ask a person for nothing.
        decision = Decision(Effect.DENY, file_refusal)
    if unreachable is not None and (conn is None or decision.effect is not Effect.DENY):
        # Neither run nor held: the system it routes to is gone.
        decision = Decision(Effect.DENY, unreachable, reason_code=DATA_RIGHTS)
    #: None: not listed yet. Listed and empty is another thing: then the run has no tool.
    listed = ctx.get("tool_schemas")
    if (
        listed is not None
        and body.name not in {str(raw.get("name")) for raw in listed}
        and routed is None
        and not is_control_call
        and tc.name not in _LOCAL_TOOLS
        and decision.effect is not Effect.DENY
    ):
        # No tool of this run: held, its card would name a system it does not go to, and the
        # yes to it could never be carried out.
        decision = Decision(Effect.DENY, f"unknown tool {tc.name!r}")
    #: Set when where this tool takes a file is still unknown: then it is
    #: never held, and never run on an approval (here, and at the gate below).
    unknown_files = _unknown_files_refusal(ctx, body.name, None if is_control_call else conn)
    if file_refusal is None and unknown_files and decision.effect is Effect.REQUIRE_APPROVAL:
        decision = Decision(Effect.DENY, unknown_files)
    if conn is not None:
        decision = await apply_check(
            db, run=run, conn=conn, decision=decision, check=data_check, ctx=ctx
        )
        await store_notes(db, run)
    stripped, justification = strip_justification(tc.arguments)
    tc.arguments = stripped
    transcript = list(ctx.get("transcript", []))
    for message in reversed(transcript):
        calls = message.get("tool_calls", [])
        matched = next((call for call in calls if call.get("id") == tc.id), None)
        if matched is not None:
            core = is_core_call(tc.name, routed=renamed)
            matched["arguments"] = kept_arguments(tc.name, tc.arguments, core=core)
            break
    ctx["transcript"] = transcript
    # Honour an operator's earlier decision on this exact call (resume) -- an
    # approval only until the call it approved has run once.
    approved_call = False
    is_local = tc.name in _LOCAL_TOOLS
    #: The person's yes the call runs on, once claimed for it.
    yes: str | None = None

    async def _approve() -> bool:
        """An approval for THIS call, claimed before it runs (one approval,
        one call). A local tool already ran in the shell, on the approval
        /step claimed for its call id (`_local_allowed`) -- never on one
        claimed here, after the fact."""
        if is_local:
            return (
                body.local_result is not None
                and decisions.claimed_call(tc.id, this_call) is not None
            )
        if decisions.get(this_call) != "approve":
            return False
        nonlocal yes
        yes = await claim_approval(db, run, decisions, this_call, call_id=tc.id, ctx=ctx)
        return yes is not None

    if decision.effect is Effect.REQUIRE_APPROVAL:
        if await _approve():
            approved_call = True
            decision = guardrail_runtime.approved(decision)
        elif decisions.get(this_call) == "reject":
            decision = Decision(Effect.DENY, rejection_text(decisions.entry(this_call)))
    decision = told_why(decision, decisions, this_call)
    decision = await told_of_changed_system(
        db, run=run, decisions=decisions, call=this_call, decision=decision, ctx=ctx
    )

    tool_schema = next(
        (
            raw
            for raw in ctx.get("tool_schemas", [])
            # Listed under the name the model saw, which a route qualifies.
            if isinstance(raw, dict) and raw.get("name") == body.name
        ),
        None,
    )
    annotations = tool_schema.get("annotations") if tool_schema is not None else None
    typed_annotations = annotations if isinstance(annotations, dict) else None
    idempotent = typed_annotations is not None and typed_annotations.get("idempotentHint") is True
    gate_verdict = None
    tier = None
    # A reading core tool that runs under the routine frame denial still
    # reaches the web: it asks per host too.
    if decision.effect is Effect.ALLOW or (
        runs_under_routine_denial(
            decision, tc.name, core_call=is_control_call and not is_edition_call
        )
        and tc.name in WEB_TOOLS
    ):
        # The one gate computation (`_b_gate`), shared with /step's local
        # verdict and a held call's re-run, so they can never disagree. A
        # renamed call is the connection's: tiered by its scopes, never by a
        # core tool's static tier.
        gate_verdict = _b_gate(
            harness,
            tc,
            advertised=body.name,
            renamed=renamed,
            conn=conn,
            pinned=pinned,
            active_skills=active_skills,
            schemas=ctx.get("tool_schemas", []),
            guardrails=guardrails,
            rules_decided=guardrail_runtime.rules_decided(decision),
            web_consent=(
                await web_consent_now(db, run, harness.state)
                if tc.name in WEB_TOOLS
                else frozenset()
            ),
            web_refusal=(
                web_call_refusal(
                    agent,
                    tc.name,
                    tc.arguments,
                    source=run.source,
                    context=ctx,
                    definition=pinned["definition"],
                    skill_texts=[s.definition.instruction for s in active_skills],
                )
                if is_control_call and not is_edition_call and tc.name in WEB_TOOLS
                else None
            ),
        )
        tier = gate_verdict.tier
        if gate_verdict.effect == "ask":
            if unknown_files:
                decision = Decision(Effect.DENY, unknown_files)
            elif approved_call or await _approve():
                approved_call = True
                decision = guardrail_runtime.approved(decision)
            elif decisions.get(this_call) == "reject":
                decision = Decision(Effect.DENY, rejection_text(decisions.entry(this_call)))
            else:
                decision = Decision(Effect.REQUIRE_APPROVAL, gate_verdict.preview)
        elif gate_verdict.effect == "deny":
            decision = Decision(Effect.DENY, gate_verdict.reason)
        if asked and not approved_call and decision.effect is Effect.ALLOW:
            # Not held any more, but it runs as asked on that approval: claimed
            # all the same, so that it does so once.
            if await _approve():
                approved_call = True
            else:
                decision = Decision(Effect.DENY, "its approval was used up; ask again")
        elif not approved_call and decision.effect is Effect.ALLOW and not is_local:
            # Nor when the rules let it through since: a yes to this very call is one
            # more time, and used up by it.
            approved_call = await _approve()
    elif decision.effect is Effect.REQUIRE_APPROVAL and guardrail_runtime.rules_decided(decision):
        # Held by the agent's rules: the gate's own refusals (a procedure,
        # read-before-write) still come first -- a person must not be asked
        # to approve a call that would only be refused. Its posture is the
        # rules' already.
        hold_probe = _b_gate(
            harness,
            tc,
            advertised=body.name,
            renamed=renamed,
            conn=conn,
            pinned=pinned,
            active_skills=active_skills,
            schemas=ctx.get("tool_schemas", []),
            guardrails=guardrails,
            rules_decided=True,
        )
        if hold_probe.effect == "deny":
            decision = Decision(Effect.DENY, hold_probe.reason)

    if (
        decision.effect is Effect.REQUIRE_APPROVAL
        and conn is not None
        and (
            full := await usage_full(
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                tool_key=conn.name,
                limits=guardrail_runtime.usage_limits(
                    guardrails,
                    connection=conn.name,
                    tool=tc.name,
                    tier=call_tier,
                    right=required_right(tc.name, scopes),
                    config=cfg,
                    arguments=tc.arguments,
                ),
            )
        )
    ):
        # Never ask a person to approve a call the usage limit would refuse
        # once approved.
        decision = Decision(Effect.DENY, usage_limit_reason(full))
    if (
        decision.effect is Effect.REQUIRE_APPROVAL
        and conn is not None
        and not is_control_call
        and stands_for(cfg, tc.name) is not None
    ):
        too_far = await check_blast_radius(
            db,
            tenant_id=run.tenant_id,
            run_id=run.id,
            frame=frame,
            identities=changed_records(tc.name, tc.arguments, focus_spec, cfg, run_id=run.id),
        )
        if too_far is not None:
            # Nor one that reaches more records than a run may change.
            decision = Decision(Effect.DENY, too_far.removeprefix("ERROR: "))

    # A reading core tool runs under the frame's routine verdict on a
    # connection it does not belong to: audited as the ALLOW that applied,
    # with its result, like the in-process engine (spec §5.7).
    # The task a core tool runs against; without one, none is dispatched.
    task = await db.get(m.Task, run.task_id) if run.task_id is not None else None
    # Only a call this endpoint dispatches to the core tool: never one a route
    # renamed to a core name (it goes to the connection), never an edition
    # call, and none without a task to run it against.
    audited, audit_terms = audited_decision(
        decision,
        tc.name,
        core_call=is_control_call and not is_edition_call and task is not None,
    )
    ran_despite_denial = bool(audit_terms)
    # A test run (agent/rehearsal.py): decided here, after the policy (a denial
    # stays a denial) and before an approval is raised or anything dispatched.
    rehearsal = is_rehearsal(run)
    simulated: Simulated | None = (
        decide_dispatch(
            body.name,
            edition=is_edition_call,
            skill=not renamed and tc.name in skill_tool_names,
            tier=lambda: (
                tier
                or _call_tier(
                    tc,
                    advertised=body.name,
                    renamed=renamed,
                    conn=conn,
                    schemas=ctx.get("tool_schemas", []),
                )
            ),
            needs_approval=decision.effect is Effect.REQUIRE_APPROVAL,
        )
        if rehearsal and (decision.effect is not Effect.DENY or ran_despite_denial)
        else None
    )
    if simulated is not None:
        # Audited below as the policy decided it (`audited`).
        decision = Decision(Effect.ALLOW, "simulated in a rehearsal")

    #: Refused, and no tool of the run.
    nobodys = (
        audited.effect is Effect.DENY
        and unreachable is None
        and not is_control_call
        and _route_of(run.context, body.name) is None
        and is_nobodys(
            body.name,
            offered={str(raw.get("name")) for raw in ctx.get("tool_schemas") or []},
            withheld=ctx.get("tool_withheld") or {},
            connections=[c.name for c in await batch.connections(db, run, dept)],
        )
    )
    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="agent",
        actor_id=agent.id,
        category="tool_action",
        action=f"tool.call:{tc.name}",
        # An edition call keeps its arguments out of the audit; its own
        # `edition_tool.called` event is the record of it.
        resource=(
            {"tool": tc.name, **run_link(run.id, run.context), **audit_terms}
            if edition.claims(tc.name)
            else {
                "tool": tc.name,
                "arguments": told_arguments(
                    tc.name,
                    tc.arguments,
                    core=is_core_call(tc.name, routed=renamed),
                    nobodys=nobodys,
                ),
                **run_link(run.id, run.context),
                **audit_terms,
            }
        ),
        decision=audited.effect.value,
        reason=audited.reason or None,
        originating_operator=run.context.get("originating_operator"),
    )

    if decision.effect is Effect.REQUIRE_APPROVAL:
        step_timings = ctx.setdefault("stepTimings", [])
        closed_step_timing: dict[str, Any] | None = None
        if step_timings and "_t0" in step_timings[-1]:
            closed_step_timing = finish_step(step_timings[-1])
        # Which record this call is about, resolved from the same helpers the
        # containerized gateway's equivalent branch uses -- so a held write
        # looks identical to an operator whichever runtime raised it.
        held_ctx = await _link_ctx()
        held_record = the_record(record_identities(tc.name, tc.arguments, focus_spec, cfg))
        link = (
            link_for(held_ctx, entity=held_record[0], ref=held_record[1], args=tc.arguments)
            if held_record is not None
            else None
        )
        # A web host (or search) asked on the member's own chat turn is their
        # card (`connections.direct_access.web_hold`), as on the in-process
        # engine; every other card is the department's.
        hold_terms: tuple[str, dict[str, Any], dict[str, Any]] | None = None
        if gate_verdict is not None and gate_verdict.scope is not None:
            from oc8.connections.direct_access import own_chat_turn, web_hold

            own_turn = await own_chat_turn(db, run)
            if own_turn is not None:
                hold_terms = await web_hold(
                    db, direct=own_turn, agent=agent, scope=gate_verdict.scope
                )
        # A call that takes a file: which file, where it goes, and (rendered
        # once the card is committed) a preview of it (`oc8.previews.card`).
        file_terms = await held_file_terms(
            db,
            files=RunFiles.of(run),
            arguments=tc.arguments,
            paths=_call_file_paths(ctx, body.name) or [],
        )
        ar = await raise_approval(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            task_id=run.task_id,
            action_type="tool_send",
            title=hold_terms[0]
            if hold_terms is not None
            else f"{agent.name} wants to call {tc.name}",
            detail=decision.reason,
            payload={
                "tool": tc.name,
                "arguments": tc.arguments,
                "justification": justification,
                "run_id": str(run.id),
                # Held by the rules before the gate ran: the same question
                # the gate would ask.
                "preview": (
                    gate_verdict.preview
                    if gate_verdict is not None
                    else harness.preview(
                        tc,
                        connection=conn.name if conn is not None else "oc8",
                        config=cfg,
                        record_label=describe_call(tc.name, tc.arguments, focus_spec, cfg) or "",
                    )
                    if guardrail_runtime.rules_decided(decision)
                    else ""
                ),
                # A web-access ask: the host (or `web_search`) it is about,
                # with what "always allow" reads (approvals.allow_rules), as
                # the in-process engine stores them: its tier, and the
                # connection -- None for the core tool, no key for a
                # connection's tool of the same name (never a rule).
                **(
                    {
                        "scope": gate_verdict.scope,
                        "risk_tier": gate_verdict.tier,
                        **(
                            {"connection_id": None}
                            if is_control_call and not is_edition_call
                            else {}
                        ),
                    }
                    if gate_verdict is not None and gate_verdict.scope is not None
                    else {
                        # Any other held call: its tier and connection, as the
                        # engine stores them (`engine._card_connection`), so
                        # "Immer erlauben" is offered alike in both runtimes.
                        "risk_tier": card_tier(
                            call_tier, tc.name, tc.arguments, scopes=scopes, config=cfg
                        ),
                        **(
                            {"connection_id": None}
                            if is_control_call and not is_edition_call
                            else {"connection_id": str(conn.id)}
                            if conn is not None and not is_control_call
                            else {}
                        ),
                    }
                ),
                # Why the call is held, for "Immer erlauben"
                # (`guardrails.card_rule`), as the in-process engine stores it.
                **(
                    {"guardrail": held_by}
                    if (
                        held_by := card_guardrail(
                            decision.context,
                            connection=conn.name if conn is not None else None,
                            tool=tc.name,
                            gate=gate_verdict,
                        )
                    )
                    else {}
                ),
                **({"record_url": link} if link else {}),
                **(hold_terms[1] if hold_terms is not None else {}),
                **file_terms,
            },
            record_url=link,
            related_links=related_links(held_ctx, tc.arguments),
            **(hold_terms[2] if hold_terms is not None else {}),
        )
        # Record the suspend verdict so the isolated runtime maps the run to
        # waiting_for_approval after the container exits.
        await write_back_context(
            db,
            run,
            before=ctx_before,
            after={
                **ctx,
                "isolated_result": {
                    "status": "waiting_for_approval",
                    "output": decision.reason or "",
                },
            },
        )
        # The parked call itself, at parity with the in-process engine's own
        # require-approval append: without this the timeline of an isolated
        # run simply loses the step a human is being asked about, which is
        # the one step they most need to see. The write-back above is one SQL
        # statement already ordered before this append; commit ONCE after
        # both, since a commit in between would unbind the tenant GUC.
        await db.flush()
        parked_call: dict[str, Any] = {
            "tool": tc.name,
            "arguments": tc.arguments,
            "decision": "require_approval",
            "step": int(ctx.get("steps", 0)),
            "connection": conn.name if conn is not None else None,
            "state": "awaiting_approval",
            "reason": decision.reason,
        }
        await append_tool_call(db, run, parked_call)
        # Parked, not sent: logged once the approved call runs (a no-op here).
        await record_outbound_call(db, run, parked_call)
        # Decided while the tenant is still bound (the commit unbinds it, and
        # the card's department is read under RLS), sent once it commits.
        await publish_created(db, ar, after_commit=True)
        await db.commit()
        await publish_run_tool_call(
            run.tenant_id, run_id=run.id, agent_id=run.agent_id, db=db, call=parked_call
        )
        if closed_step_timing is not None:
            await publish_run_step_timing(
                run.tenant_id,
                run_id=run.id,
                agent_id=run.agent_id,
                db=db,
                timing=step_timing_dto(closed_step_timing),
            )
        return ToolResult(status="waiting_for_approval", output=decision.reason or "")

    definition = pinned["definition"] if isinstance(pinned["definition"], dict) else {}
    # Ledger outward attribution must follow the tool that actually ran.
    # B4 may replace tc with ask_user / request_decision; keep the gated name.
    gated_tool_name = tc.name
    if (
        decision.effect is Effect.ALLOW
        and simulated is None
        and gate_verdict is not None
        and should_clarify(
            gate_verdict.tier,
            allowed_unasked=gate_verdict.effect == "allow" and not approved_call,
            clarify_enabled=definition.get("clarify_before_irreversible") is not False,
            already_done=harness.state.clarification_done,
        )
    ):
        clarify_tier = gate_verdict.tier
        clarify_tool = tc.name
        transcript_for_ctx = list(ctx.get("transcript", []))
        run_context = next(
            (
                entry.get("content", "")
                for entry in transcript_for_ctx
                if entry.get("role") == "user"
                and isinstance(entry.get("content"), str)
                and entry["content"].startswith("# Run context")
            ),
            "",
        )
        call_json = json.dumps(
            {"name": tc.name, "arguments": strip_justification(tc.arguments)[0]},
            sort_keys=True,
        )
        clarify_msgs = clarification_prompt(
            task_text=str(ctx.get("task", "")),
            run_context=run_context,
            ledger_block=render_ledger_block(harness.state.ledger),
            call_json=call_json,
        )
        settings = get_settings()
        pinned_model_id = pinned_model_config_id(pinned)
        model_config = await db.get(m.ModelConfig, pinned_model_id) if pinned_model_id else None
        if model_config is not None:
            provider, model = model_config.provider, model_config.model
        else:
            provider = (agent.presentation or {}).get("provider", settings.default_model_provider)
            model = settings.default_model
        contains_restricted = bool(ctx.get("contains_restricted", False))
        resolved_params = resolve_params(model_config, agent=agent, definition=pinned["definition"])

        async def _complete(
            msgs: list[NeutralMessage],
            sampling_params: ModelParams,
            req_id: uuid.UUID,
        ) -> Any:
            return await accumulate_stream(
                stream_completion_with_fallback(
                    db,
                    get_model_router(),
                    tenant_id=run.tenant_id,
                    agent_id=agent.id,
                    primary=model_config,
                    no_config_provider=provider,
                    no_config_model=model,
                    messages=msgs,
                    tools=[],
                    params=sampling_params,
                    request_id=req_id,
                    contains_restricted=contains_restricted,
                ),
                on_text=None,
            )

        reply_text = "NONE"
        try:
            clarify_req_id = uuid.uuid4()
            clarify_result = await _complete(
                clarify_msgs,
                replace(resolved_params, temperature=0.0),
                clarify_req_id,
            )
            await record_usage(
                db,
                tenant_id=run.tenant_id,
                request_id=clarify_req_id,
                model=clarify_result.model,
                provider=clarify_result.provider,
                tokens_in=clarify_result.usage.tokens_in,
                tokens_out=clarify_result.usage.tokens_out,
                cache_read_tokens=clarify_result.usage.cache_read_tokens,
                cache_write_tokens=clarify_result.usage.cache_write_tokens,
                agent_id=agent.id,
                department_id=agent.department_id,
                member_id=await usage_member_id(db, run),
            )
            reply_text = clarify_result.text or ""
        except Exception:
            logger.warning(
                "clarification checkpoint failed for tool=%s",
                clarify_tool,
                exc_info=True,
            )
        tc = apply_clarification(tc, reply_text, chat=run.source == "chat", state=harness.state)
        facts = parse_clarification(reply_text)
        logger.info(
            "clarification checkpoint tool=%s tier=%s %s",
            clarify_tool,
            clarify_tier,
            facts if facts is not None else "NONE",
        )
        harness.store(ctx)

    suspend: str | None = None
    pending_questions: list[dict[str, Any]] | None = None

    # A core-owned tool goes through the SAME dispatcher as the in-process engine
    # (oc8.agent.control_tools). It returns None for a connection tool, which then
    # falls through to the MCP server below. (`task` is loaded before the
    # tool.call audit, which needs to know whether a core tool can run.)
    # Tool-call timing, at parity with the in-process engine (agent/engine.py's
    # own `_tool_call_started_at`/`_tool_call_dispatched` pair, same key names
    # and same millisecond unit). Without this the container/isolated runtime
    # writes `context->'toolCalls'` entries with no `durationMs` at all, and
    # every agent on that runtime reports `avgToolCallDurationMs: null` forever
    # -- the "container parity is not automatic" trap, since the two runtimes
    # rebuild this append independently.
    started_at = dt.datetime.now(dt.UTC)
    #: False on the branches below that refuse the call before it is dispatched
    #: anywhere; those entries omit both timing keys rather than record a
    #: near-zero duration for a call that never ran.
    dispatched = True
    tool_error: ToolError | None = None
    overview: str | None = None
    cite: str | None = None
    #: A frame denial's PDP reason, for the call record (tool_error carries
    #: the model's sentence instead).
    denial_record_reason: str | None = None
    precomputed_duration_ms: int | None = None
    #: The files this call's result kept (oc8.agent.run_files), bytes included.
    kept_files: list[KeptFile] = []
    #: The login the call went out on and whose it was, kept from before: it may be removed
    #: meanwhile.
    sent_on: SessionLogin | None = None
    source = conn.name if conn is not None else "oc8"
    writes = required_right(tc.name, scopes) != "read"
    # Without a login nothing was judged: the call goes on to fail for want of
    # one, never to an earlier call's answer.
    may_answer = data_check.may_answer
    #: The claims this very call made, given back if it creates nothing.
    claimed: list[tuple[str, str]] = []
    created_nothing = False
    access_identities = record_identities(tc.name, tc.arguments, focus_spec, cfg)
    identities = (
        changed_records(tc.name, tc.arguments, focus_spec, cfg, run_id=run.id)
        if writes and may_answer
        else ()
    )
    record_label = describe_call(tc.name, tc.arguments, focus_spec, cfg) or (
        " ".join(access_identities[0]) if len(access_identities) == 1 else ""
    )
    clock.mark("guards")
    control = (
        None
        if simulated is not None
        else await execute_control_tool(
            db,
            tenant_id=run.tenant_id,
            agent=agent,
            task=task,
            tc=tc,
            decision=decision,
            assigned_skills=assigned_skills,
            active_skills=active_skills,
            mcp_conn=conn,
            originating_operator=run.context.get("originating_operator"),
            run_id=run.id,
            pinned=pinned,
            local_result=body.local_result,
            harness_state=harness.state,
            active_procedure_skills=[s for s in active_skills if s.definition.steps],
            edition_offer=edition,
            # The procedure the model gets names where the skill's files are
            # in this container -- when they were put there.
            skill_files=(
                ctx[SKILL_FILES_KEY] if isinstance(ctx.get(SKILL_FILES_KEY), dict) else None
            ),
        )
        if task is not None and is_control_call
        # Never on to the MCP server: an edition call with no task to run
        # it against is refused here.
        else (
            ControlOutcome(output=f"ERROR: unknown tool {tc.name!r}") if is_edition_call else None
        )
    )

    if control is not None:
        # A core tool runs here, in the control plane: its `call` phase.
        clock.mark("call")
        output = control.output
        source = "oc8"
        if control.images:
            if ctx.get(VISION_KEY):
                # Shown at the start of the next /step, after every tool
                # result of this turn. Never in `output`.
                ctx[PENDING_IMAGES_KEY] = queue_viewed_images(
                    ctx.get(PENDING_IMAGES_KEY), control.images
                )
            else:
                output = f"ERROR: view_images needs a model that can see images; {_NO_VISION}"
        if output.startswith("ERROR:"):
            tool_error = ToolError(
                kind="control",
                message=output.removeprefix("ERROR: ").strip(),
            )
        suspend = control.suspend
        pending_questions = control.questions
        if rehearsal and suspend is not None:
            # Nobody answers during a test run.
            simulated = human_wait("user" if suspend == "waiting_for_input" else "approval")
            output = simulated.output
            suspend = None
            pending_questions = None
        if control.contains_restricted:
            # Read by every later /step's completion (see above): the router
            # then refuses a cloud model or fallback for this run.
            ctx["contains_restricted"] = True
        if control.pending_run is not None:
            # The executor publishes it after committing -- never this request: the
            # worker could otherwise read a run whose row isn't durably visible.
            ctx["pending_runs"] = [*ctx.get("pending_runs", []), str(control.pending_run)]
        if control.activated_skill is not None:
            # There is no loop here to hold the activation, so it lives on the run
            # and the next /step recomputes the narrowed tool list from it.
            ctx["active_skill_ids"] = [
                *ctx.get("active_skill_ids", []),
                str(control.activated_skill.skill_version_id),
            ]
            # Only the active-set is tracked here (it drives tool narrowing on the
            # next /step). The skill's procedure travels in the tool result itself,
            # so no extra message is injected -- see execute_control_tool.
        if control.rendered_component is not None:
            # Durable copy first -- an unattended run (chat/cron) has no live
            # viewer to catch the WS-only event below, so this is the only
            # copy that survives past the moment it fired (see GET /runs/{id}).
            ctx["rendered_components"] = [
                *ctx.get("rendered_components", []),
                control.rendered_component,
            ]
            # Unlike pending_run above, this event carries its whole payload
            # inline (run_id + props) -- no consumer needs to look up a row
            # that isn't committed yet, so publishing before the request's
            # terminal commit is safe here.
            await publish_run_content(
                db,
                tenant_id=run.tenant_id,
                agent_id=run.agent_id,
                event={
                    "type": "run.component_rendered",
                    "data": {"run_id": str(run.id), **control.rendered_component},
                    "source": f"oc8/run/{run.id}",
                },
            )
        if control.todos is not None:
            # Whole-list replace, unlike rendered_components above -- this IS
            # the current state, not a log of every call. See RunResult.todos.
            ctx["todos"] = control.todos
            # Live tab open on this run right now: without this, the frontend's
            # `useRun` cache only ever sees the todos captured at its initial GET
            # fetch (no polling, everything else after that is WS-patched) -- an
            # already-open Live Log would show a stale or empty list until the
            # viewer navigated away and back. Same "durable copy + live event"
            # split as rendered_component above.
            await publish_run_content(
                db,
                tenant_id=run.tenant_id,
                agent_id=run.agent_id,
                event={
                    "type": "run.todos_updated",
                    "data": {"run_id": str(run.id), "todos": control.todos},
                    "source": f"oc8/run/{run.id}",
                },
            )
    elif simulated is not None:
        # Recorded, not run: the model reads the simulated result as the
        # tool's answer.
        output = simulated.output
        source = "oc8"
        dispatched = False
    elif decision.effect is Effect.DENY:
        reason = decision.reason or "denied"
        output = f"ERROR: {reason}"
        denied = tool_denied(
            decision,
            frame=frame,
            agent=agent,
            conn=conn,
            narrowing=pinned["narrowing"] or {},
        )
        if denied is not None:
            # The PDP's reason stays on the call record; the model reads the
            # sentence it can pass on.
            denial_record_reason = reason
            reason = denied.sentence()
            output = denied.model_message()
            await record_tool_denied(db, run, denied, ctx=ctx)
        source = "oc8"
        tool_error = ToolError(kind="deny", message=reason)
        dispatched = False
    elif conn is None:
        output = "ERROR: no tool server available"
        tool_error = ToolError(kind="deny", message="no tool server available")
        dispatched = False
    elif (
        blast_refusal := await check_blast_radius(
            db,
            tenant_id=run.tenant_id,
            run_id=run.id,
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
        dispatched = False
    elif (
        claim_refusal := await claim_write(
            db,
            tenant_id=run.tenant_id,
            run_id=run.id,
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
        dispatched = False
    elif (
        outward := await check_outward(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            tc=tc,
            connection_id=conn.id,
            focus_spec=focus_spec,
            outward_tools=outward_tools,
            skip_spec=cfg.get("outward_skip_spec") if isinstance(cfg, dict) else None,
            # A person approved this very call: their decision, not a repeat
            # to refuse (E2E N1).
            approved=approved_call or not may_answer,
            reader=(
                reader := await stored_reader(
                    db, data_check, run=run, agent=agent, conn=conn, tool=tc.name
                )
                if may_answer and (writes or tc.name in (outward_tools or ()))
                else Reader()
            ),
        )
    ).refusal is not None:
        # Checked before the call, not after: the point is that the recipient is
        # not reached twice, and a check that ran afterwards could only report it.
        output = outward.refusal
        source = "oc8"
        tool_error = ToolError(
            kind="deny",
            message=outward.refusal.removeprefix("ERROR: ").strip(),
        )
        dispatched = False
    elif (
        usage_hold := await reserve_usage(
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            tool_key=conn.name,
            # A replay is not a new call: it gets its first result back, even
            # at the limit, and counts nothing.
            limits=()
            if (
                early_replay := await replay_for(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    tc=tc,
                    connection_id=conn.id,
                    writes=writes and may_answer,
                    reader=reader,
                    idempotent=idempotent,
                    approval=yes,
                )
            )
            is not None
            else guardrail_runtime.usage_limits(
                guardrails,
                connection=conn.name,
                tool=tc.name,
                tier=call_tier,
                right=required_right(tc.name, scopes),
                config=cfg,
                arguments=tc.arguments,
            ),
        )
    ).refusal is not None:
        # Last before the call: anything refused above never used up the
        # agent's budget.
        await record_limit_refusal(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            tool=tc.name,
            arguments=tc.arguments,
            refusal=usage_hold.refusal,
            link=run_link(run.id, run.context),
            originating_operator=ctx.get("originating_operator"),
        )
        output = usage_hold.refusal
        source = "oc8"
        tool_error = ToolError(
            kind="deny", message=usage_hold.refusal.removeprefix("ERROR: ").strip()
        )
        dispatched = False
    else:
        # The blast radius, the claim, the outward check and the usage hold.
        clock.mark("guards")
        focus = describe_call(tc.name, tc.arguments, focus_spec, cfg)
        if focus is not None:
            await note_focus(
                db,
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                task_id=run.task_id,
                focus=focus,
                specific=names_a_record(tc.name, tc.arguments, focus_spec, cfg),
                record_url=await _record_url(),
            )
        # Idempotency (§8.7 R5), and only for calls that CHANGE something: a
        # restarted task replaying a write must get the first result rather than
        # act twice. Reads are exempt on purpose -- deduplicating a search would
        # hide the very changes the agent is meant to observe.
        replay = early_replay
        if replay is not None:
            # The first result again, not a new call (and counted nothing).
            output = replay
            called_on = reader.account
        else:
            # Whether the call reached the tool: only one that never did (its
            # environment or session could not be set up) gives its count back.
            reached_tool = precomputed is not None
            #: The login the call ran on; None for a read made ahead.
            ran_on: uuid.UUID | None = None
            if precomputed is not None:
                output = precomputed.text
                tool_error = precomputed.error
                precomputed_duration_ms = precomputed.duration_ms
                kept_files = precomputed.kept
                precomputed.handed_on = True
                # Measured while it ran ahead of its turn.
                clock.add_prefetched(
                    access_ms=precomputed.access_share_ms,
                    timing=precomputed.timing,
                    wall_ms=precomputed.wall_ms,
                )
            else:
                timing = CallTiming()
                #: Set once the access is decided: the time after it is the pool's.
                in_pool = False
                try:
                    # Resolved here, inside the guard and after the replay check:
                    # an OAuth-backed connection MINTS a token in this call, so it
                    # can fail on its own -- and that failure belongs to the model
                    # as a tool error, exactly like an unreachable bridge. A
                    # replayed write needs no bridge and now mints nothing.
                    launch = await _mcp_env(conn, db, run, tool=tc.name, ctx=ctx, asked=asked)
                    if not data_check.covers(launch.identity.login):
                        raise PermissionError(no_access_text(conn, data_check.asker))
                    ran_on = login_key(conn, launch.identity.login)
                    sent_on = await open_login(db, conn, launch.identity.login)
                    clock.mark("access")
                    in_pool = True
                    pool = pool_launch(conn, launch)
                    reached_tool = True
                    with collect_kept_files() as kept_files:
                        output = await mcp_pool.call(
                            conn.id,
                            tool=tc.name,
                            arguments=tc.arguments,
                            files=RunFiles.of(run),
                            timing=timing,
                            # Only a read is sent again when throttled; a
                            # write never is, not even after a timeout.
                            read=mcp_pool.counts_as_read(
                                account_right=launch.right,
                                call_right=required_right(tc.name, scopes),
                                annotations=typed_annotations,
                                classified=classifies(tc.name, scopes),
                            ),
                            system=conn.name,
                            **pool,
                        )
                except ElicitationNeeded as exc:
                    if rehearsal:
                        # Nobody answers during a test run.
                        simulated = human_wait("user")
                        output = simulated.output
                        reached_tool = False
                        dispatched = False
                    else:
                        output = exc.message
                        suspend = "waiting_for_input"
                        ctx["pending_elicitation"] = {
                            "connection": conn.name,
                            "tool": tc.name,
                            # The name the model saw: the re-run tiers the call
                            # with the annotations listed under it, as /tools did.
                            "advertised": body.name,
                            "arguments": dict(tc.arguments),
                            "question": exc.message,
                            "claimed": [list(identity) for identity in claimed],
                            **_skill_snapshot(active_skills),
                        }
                except Exception as exc:  # surface to the model
                    if rehearsal and isinstance(exc, ConnectionRequired):
                        # A missing account would ask the person to connect it.
                        simulated = human_wait("account")
                        output = simulated.output
                        reached_tool = False
                        dispatched = False
                    else:
                        tool_error = classify_exception(
                            exc,
                            duration_s=(dt.datetime.now(dt.UTC) - started_at).total_seconds(),
                        )
                        output = f"ERROR: {exc}"
                        created_nothing = not reached_tool or changed_nothing(exc)
                        reached_tool = reached_tool and not never_reached_the_tool(exc)
                if in_pool:
                    clock.split_pool(timing)
                else:
                    # The access was refused or failed: all of it was access.
                    clock.mark("access")
            called_on = ran_on if precomputed is None else precomputed.login
            # A call that reached the tool counts, even if it failed: the far
            # system may have acted first. One waiting for an answer has not
            # happened yet and counts when it runs.
            await usage_hold.settle(succeeded=suspend is None and reached_tool)
            # Only a successful side effect is worth recording. Recording a failure
            # would answer a legitimate retry with the old error forever.
            # A precomputed read already ran; it still has to be remembered here.
            # An elicitation has not happened yet: the same call runs again once
            # the operator answers, so this question must not become the replay.
            # Nor does a simulated answer, which never reached the tool.
            if suspend is None and simulated is None:
                await remember_outward(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    target=outward.target,
                    connection_id=conn.id,
                    output=output,
                    account=ran_on,
                )
                await record_for(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    tc=tc,
                    connection_id=conn.id,
                    writes=writes,
                    output=output,
                    idempotent=idempotent,
                    account=ran_on,
                    approval=yes,
                )
                await touches.note_touch(
                    db,
                    run=run,
                    conn=conn,
                    login=called_on,
                    tool=tc.name,
                    arguments=tc.arguments,
                    result=output,
                )
        # After the replay record (it stays raw) and before shaping (the fence
        # wraps the links too); a replay passes here as well, so a resume sees
        # the same links.
        if (
            suspend is None
            and simulated is None
            and tool_error is None
            and not output.startswith("ERROR:")
        ):
            overview = await overview_for(
                db,
                run=run,
                agent=agent,
                conn=conn,
                login=called_on,
                tool=tc.name,
                arguments=tc.arguments,
                result=output,
            )
            output, issued = await enrich_and_remember(
                db,
                tenant_id=run.tenant_id,
                scope=await link_scope(db, run=run),
                ctx=await _link_ctx(),
                tool_name=tc.name,
                arguments=tc.arguments,
                output=output,
            )
            output, cite = await number_records(
                db,
                run=run,
                conn=conn,
                login=called_on,
                check=data_check,
                tool=tc.name,
                arguments=tc.arguments,
                output=output,
                issued=issued,
            )
            if issued and writes:
                await note_approved_result(
                    db,
                    tenant_id=run.tenant_id,
                    task_id=run.task_id,
                    tool_names=(tc.name,),
                    arguments=tc.arguments,
                    urls=issued,
                )

    if created_nothing or not dispatched:
        await give_back_created(db, tenant_id=run.tenant_id, run_id=run.id, taken=claimed)
    succeeded = suspend is None and tool_error is None and not output.startswith("ERROR:")
    # A file the call fetched goes to the shell, for /workspace/input; the
    # model reads where it is, never its bytes. Ahead of the rest of the
    # output, so a spilled long result still shows the path in its preview.
    workspace_files: list[WorkspaceFile] = []
    if succeeded and kept_files and placement is not None:
        workspace_files, lines = _workspace_files(kept_files, placement)
        output = "\n".join(lines) + "\n" + output
    # harness.shape() below prepends a "[step N/max · ...]" stamp to EVERY
    # shaped result, so the reassigned `output` no longer starts with a
    # literal "ERROR:" even for a genuine dispatched failure. call_state_for
    # needs the pre-stamp text to tell "failed" from "done" -- `succeeded`
    # just above is computed from this same unshaped value.
    _tool_call_output_for_state = output
    procs = _active_procedures(active_skills)
    before_sat = _satisfied_map(procs, harness)
    if succeeded:
        record_tool(harness.state.ledger, tc.name)
        # The host (or search) a person approved, once reached: later calls
        # to it this run pass the gate.
        harness.note_web_access(tc, core=is_control_call and not is_edition_call)
        if conn is not None:
            note_accesses(
                harness.state.ledger,
                access_identities,
                connection=conn.name,
                label=record_label,
                step_no=harness.state.step_no,
                wrote=writes,
                tool=tc.name,
                exempt_unverified=(tier == "outward" and tc.name == gated_tool_name),
            )
        if tier == "outward" and tc.name == gated_tool_name:
            record_outward(
                harness.state.ledger,
                connection=conn.name if conn is not None else "oc8",
                tool=tc.name,
                target=str(tc.arguments.get("target") or tc.arguments.get("to") or ""),
                step=harness.state.step_no,
            )
        if tc.name == "write_output_file":
            record_file(harness.state.ledger, str(tc.arguments.get("filename", "")))
        if tc.name in {"request_decision", "ask_user"}:
            record_decision(
                harness.state.ledger,
                tool=tc.name,
                # A structured ask has no `question`; its readable text is the output.
                question=str(tc.arguments.get("question") or (output if pending_questions else "")),
                step=harness.state.step_no,
            )
    after_sat = _satisfied_map(procs, harness)
    flip_lines = newly_satisfied_lines(skills=procs, before=before_sat, after=after_sat)

    # Stopped HERE, the moment the call itself returned -- not at the append
    # site far below, which is separated from it by the transcript rewrite and
    # a `db.flush()` whose time is this request's, not the tool's.
    duration_ms = (
        precomputed_duration_ms
        if precomputed_duration_ms is not None
        else int((dt.datetime.now(dt.UTC) - started_at).total_seconds() * 1000)
    )

    # Accumulate onto the open step record from /step; that record stays open
    # until the next /step finishes it (tool wait = sum of /tool calls before
    # the next model step). A suspend ends the step without another /step.
    step_timings = ctx.setdefault("stepTimings", [])
    closed_suspend_timing: dict[str, Any] | None = None
    if dispatched and step_timings and "_t0" in step_timings[-1]:
        open_rec = step_timings[-1]
        note_tools(open_rec, int(open_rec.get("tool_wait_ms", 0)) + duration_ms)
        if suspend is not None:
            closed_suspend_timing = finish_step(open_rec)

    # This tool call belongs to the completion /step just cached (see its own
    # ctx["pending_cache_key"] comment) -- a real failure here means that
    # completion's first-try guess was wrong, so it must not replay verbatim
    # on every identical future trigger for the rest of the cache TTL.
    if output.startswith("ERROR:") and ctx.get("pending_cache_key") is not None:
        await cache_flow.invalidate(ctx["pending_cache_key"])

    # C2 + C1 + C3 + C5 through the shared Harness, at parity with the
    # in-process engine's loop -- same error envelope, spill preview, stamp,
    # cumulative counter, and repeat tracker, just persisted on run.context
    # instead of a local closure
    # variable, since this runtime drives one tool call per HTTP request with
    # no in-memory state surviving between them. ctx["steps"] is the same
    # counter /step increments (see its own ctx["steps"] = ... line above).
    shaped = harness.shape(
        tc,
        output,
        max_steps=_max_steps(
            pinned["definition"], chat_assistant=is_assistant_chat_turn(agent, run)
        ),
        tz=str(ctx.get("tz", "UTC")),
        source=source,
        error=tool_error,
        tier=tier,
        answer_next=step_limit_wrap_up_applies(run.source, ctx),
    )
    output = shaped.output
    shaped.reminders.extend(flip_lines)
    if succeeded and shaped.spill is not None:
        record_file(harness.state.ledger, shaped.spill.filename)
    if shaped.spill is not None:
        try:
            await persist_spill(db, tenant_id=run.tenant_id, run_id=run.id, spill=shaped.spill)
        except Exception:
            logger.exception("run %s: spill persistence escaped safe boundary", run.id)
    spill_payload = (
        {"filename": shaped.spill.filename, "content": shaped.spill.content}
        if shaped.spill is not None
        else None
    )

    # Append the tool result to the transcript. This must come directly after the
    # assistant message that requested the call -- anything inserted between the
    # two invalidates the request for a strict provider.
    told = with_overview(output, cite, overview)
    transcript.append(
        _from_message(NeutralMessage(role="tool", content=told, tool_call_id=tc.id, name=tc.name))
    )
    for reminder in shaped.reminders:
        transcript.append(_from_message(NeutralMessage(role="user", content=reminder)))
    # The stored transcript keeps only the newest viewed images, whatever wrote
    # it -- counting the ones queued for the next /step, which are stored on
    # the run beside it: never more than `KEEP_VIEWED_IMAGES` in all.
    cap_stored_viewed_images(transcript, ctx.get(PENDING_IMAGES_KEY))
    harness.store(ctx)
    ctx["transcript"] = transcript
    if suspend is not None:
        # The verdict the isolated runtime reads after the container exits, so the
        # executor opens the Clarification and parks the run (same shape as the
        # approval suspend above).
        # The UNSTAMPED text: this becomes the Clarification's question (and the
        # approval's reason), which a person reads -- the "[step N/max ...]"
        # stamp is for the model's transcript only.
        ctx["isolated_result"] = {"status": suspend, "output": _tool_call_output_for_state}
        if suspend == "waiting_for_input" and pending_questions:
            # A structured ask_user (spec §4.1): its questions ride beside the
            # readable output, never inside it.
            ctx["isolated_result"]["questions"] = pending_questions
    await write_back_context(db, run, before=ctx_before, after=ctx)

    # Live Log parity with the in-process engine (agent/engine.py's
    # _live_tool_call): the append lands after the context write-back above
    # and MUST NOT be split from it by a commit -- `db` is a `tenant_session`,
    # whose RLS-scoping `app.tenant_id` GUC is `SET LOCAL` (transaction-scoped,
    # per db/session.py); a commit in between would drop the GUC and the
    # raw-SQL append below would run unbound and get RLS-rejected (see project
    # note: "Tenant GUC dies at commit"). The write-back is itself a single
    # SQL statement, so both writes are ordered within the one transaction and
    # one commit at the end covers both. The flush only sends whatever other
    # ORM changes this request made.
    await db.flush()
    live_call: dict[str, Any] = {
        "tool": tc.name,
        "arguments": kept_arguments(
            tc.name, tc.arguments, core=is_core_call(tc.name, routed=renamed)
        ),
        "result": output[:300],
        "step": int(ctx.get("steps", 0)),
        "connection": conn.name if conn is not None else None,
        "state": call_state_for(_tool_call_output_for_state, dispatched=dispatched),
    }
    if (sent_id := message_id_of(_tool_call_output_for_state)) is not None:
        # From the whole output: `result` is cut.
        live_call[MESSAGE_ID_KEY] = sent_id
    if dispatched and created_nothing:
        live_call[CHANGED_NOTHING_KEY] = True
    if dispatched:
        live_call["startedAt"] = started_at.isoformat()
        live_call["durationMs"] = duration_ms
    else:
        live_call["reason"] = denial_record_reason or (
            tool_error.message if tool_error is not None else None
        )
    if simulated is not None:
        # Not run, not refused either: the run carried on as if it had worked.
        live_call.pop("reason", None)
        live_call = mark_simulated({**live_call, "state": "done"}, simulated)
    if dispatched and suspend is None and (decision.effect is Effect.ALLOW or ran_despite_denial):
        # With the timeline entry and before the one commit below, so the call
        # and its result commit together. A suspended call (asked a question,
        # parked) has no result yet.
        await audit_tool_result(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            tool=tc.name,
            link=run_link(run.id, run.context),
            connection=None if control is not None or conn is None else conn.name,
            ok=succeeded,
            duration_ms=duration_ms,
            originating_operator=run.context.get("originating_operator"),
            detail=control.result_detail if control is not None else None,
        )
    if dispatched:
        # The row cannot hold the commit that stores it: its `after` ends
        # here, and `durationMs` is the sum of its phases. (`note_tools` and
        # the audit above keep the call's own time.)
        clock.mark("after")
        live_call["phases"] = clock.phases()
        live_call.update(clock.pool_facts())
        live_call["durationMs"] = clock.total_ms()
    await append_tool_call(db, run, live_call)
    await record_outbound_call(db, run, live_call, sent_on=sent_on)
    await db.commit()
    if dispatched:
        # The metric's `after` runs on through the commit.
        clock.mark("after")
        record_tool_phases(clock.phases(), path="isolated")
    await publish_run_tool_call(
        run.tenant_id, run_id=run.id, agent_id=run.agent_id, db=db, call=live_call
    )
    if closed_suspend_timing is not None:
        await publish_run_step_timing(
            run.tenant_id,
            run_id=run.id,
            agent_id=run.agent_id,
            db=db,
            timing=step_timing_dto(closed_suspend_timing),
        )

    if suspend is not None:
        return ToolResult(status=suspend, output=output, spill=spill_payload)
    return ToolResult(
        # A core read that ran under the routine frame denial ran: "denied"
        # would make the code-mode SDK raise ToolDenied over its output.
        status=("denied" if decision.effect is Effect.DENY and not ran_despite_denial else "ok"),
        output=told,
        spill=spill_payload,
        simulated=simulated is not None,
        files=workspace_files,
    )


def _workspace_files(
    kept: list[KeptFile], placement: _Placement
) -> tuple[list[WorkspaceFile], list[str]]:
    """`kept` as the shell writes them into /workspace/input, each under a
    safe name `placement` does not have yet, while its byte budget lasts;
    and one line per kept file for the model -- path, file id, type and size,
    never the bytes. A file past the budget stays a run file only."""
    placed: list[WorkspaceFile] = []
    lines: list[str] = []
    for file in kept:
        size = len(file.raw)
        if size > placement.budget:
            limit_mb = get_settings().run_tool_files_max_bytes // (1024 * 1024)
            lines.append(
                f"[File kept as run file {file.file_id} ({file.mime_type}, {size} bytes); "
                f"not placed in {INPUT_PATH}: the files of one response may be at most "
                f"{limit_mb} MB together. Download it again in a call of its own.]"
            )
            continue
        placement.budget -= size
        name = unique_input_name(file.name, placement.taken)
        placement.taken.add(name)
        entry = WorkspaceFile(
            path=f"{INPUT_PATH}{name}",
            file_id=str(file.file_id),
            content_b64=base64.b64encode(file.raw).decode(),
            size=size,
            mime_type=file.mime_type,
        )
        placed.append(entry)
        lines.append(
            f"[File placed at {entry.path} ({entry.mime_type}, {size} bytes), "
            f"file id {entry.file_id}.]"
        )
    return placed, lines


# ------------------------------------------------------------------ run files


@router.get(
    "/internal/agent/{run_id}/files/{file_id}",
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def get_run_file(
    run_id: uuid.UUID,
    file_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> Response:
    """A file of the run, for its own sandbox to pull into its workspace.

    A CLI runtime's tool results reach it through the tool gateway, which
    cannot write into the sandbox; the gateway tells the agent the command
    that fetches each kept file from here (`oc8.api.mcp_gateway`). Only a
    file the run itself owns, never another run's or a chat's, and no larger
    than an isolated run's placement allows (`run_tool_files_max_bytes`).
    Served as an opaque download."""
    run = await _run_for_token(run_id, db, principal)
    if RunState(run.state) in TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"the run has ended ({run.state})")
    row = await db.get(m.FileAttachment, file_id)
    if (
        row is None
        or row.tenant_id != run.tenant_id
        or row.owner_type != "agent_run"
        or row.owner_id != run.id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "file not found")
    if row.size_bytes > get_settings().run_tool_files_max_bytes:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "file too large to place")
    raw = await s3.get_object(row.bucket_key)
    return Response(
        content=raw,
        media_type="application/octet-stream",
        headers={"Content-Disposition": "attachment", "X-Content-Type-Options": "nosniff"},
    )


# --------------------------------------------------------------------- finish


class FinishBody(BaseModel):
    status: str  # done | failed
    output: str = ""


@router.post(
    "/internal/agent/{run_id}/finish",
    dependencies=[Depends(unguarded("run-scoped agent token, verified by the route itself"))],
)
async def finish(
    run_id: uuid.UUID,
    body: FinishBody,
    db: DbSession,
    principal: CurrentPrincipal,
) -> dict[str, str]:
    run = await _isolated_run_for_token(run_id, db, principal)
    # The executor (which is driving the container) applies the state transition
    # from the RunResult it builds; here we only record the shell's verdict.
    run.context = {**run.context, "isolated_result": {"status": body.status, "output": body.output}}
    # The bound connection's sessions are left to the pool's idle timeout
    # (`OC8_MCP_SESSION_IDLE_S`): closing them here ended reuse across runs
    # and could cut another run's call on the same session in half. A
    # connection edit still closes them all (`mcp_pool.close`).
    await db.commit()
    return {"status": "recorded"}
