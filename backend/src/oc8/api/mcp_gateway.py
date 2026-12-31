"""oc8 as the tool gateway: an MCP server agent containers talk to (§8.7 R2).

The container is configured with exactly one MCP server -- us -- and never learns
the real one exists. Credentials are resolved control-plane-side, every call goes
through the PEP (§5.3), and a call over the department's threshold parks the run
for a human. That last part is the reason this exists: the >3000 € approval is
enforceable only because the call passes through here.

Same principle as the LLM gateway: speak the protocol the harness already speaks.
A Claude-Agent-SDK-style runtime knows how to use a remote MCP server, so that is
the seam rather than a bespoke REST shape it would have to learn.

JSON-RPC over a single POST, which is what MCP's streamable-HTTP transport is. A
plain JSON response is a valid reply; SSE is only needed for server-initiated
messages, and this server initiates none.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import text

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.blast_radius import alarm as blast_alarm
from oc8.agent.blast_radius import new_records, records_per_run, records_touched
from oc8.agent.blast_radius import refusal as blast_refusal
from oc8.agent.bulk_calls import (
    changed_records,
    describe_call,
    names_a_record,
    record_identities,
    stands_for,
    the_record,
)
from oc8.agent.claims import claim_records, give_back_created
from oc8.agent.claims import refusal as claim_refusal
from oc8.agent.control_tools import (
    ASK_USER,
    CHAT_FILE_TOOLS,
    CONTROL_TOOL_NAMES,
    DELEGATE_TASK,
    MEMORY_WRITE,
    NOTIFY_OWNER,
    OWN_NOTE_WRITE,
    READ_CHAT_FILE,
    READ_CONTEXT,
    RENDER_COMPONENT,
    REQUEST_DECISION,
    SEARCH_CHAT_FILES,
    SEARCH_KNOWLEDGE,
    SEARCH_MEMORY,
    SUGGEST_REPLIES,
    execute_control_tool,
    has_readable_context,
)
from oc8.agent.elicitation import ElicitationNeeded
from oc8.agent.engine import _authorize, _call_sig
from oc8.agent.harness.call_phases import PhaseClock
from oc8.agent.harness.stages.b_authorize import NO_RECORD_VALUES, is_core_call, mode_withholds
from oc8.agent.harness.stages.b_blast_radius import check_blast_radius
from oc8.agent.harness.stages.b_risk_tier import RiskTier, card_tier, classify_tier
from oc8.agent.harness.stages.b_usage_limit import (
    record_limit_refusal,
    reserve_usage,
    usage_full,
    usage_limit_reason,
)
from oc8.agent.mcp_auth import declared_recipient_fields as _declared_recipient_fields
from oc8.agent.mcp_pool import CallTiming, changed_nothing, never_reached_the_tool
from oc8.agent.outward import (
    delivery_refusal,
    outward_target,
    remember_delivery,
)
from oc8.agent.provenance import fence, shorten_long_strings
from oc8.agent.rehearsal import Simulated, decide_dispatch, human_wait, is_rehearsal
from oc8.agent.run_files import (
    FilePath,
    FileReferenceError,
    KeptFile,
    RunFiles,
    collect_kept_files,
    decode_file_paths,
    file_ids_of,
    pin_and_check_file_arguments,
)
from oc8.agent.tool_idempotency import (
    record_invocation,
    replayed_result,
    warn_unclassified_connection,
)
from oc8.agent.tool_routing import Route, build_routes, is_nobodys, resolve
from oc8.agent.tool_semantics import (
    focus_ref_id,
    record_title,
)
from oc8.agents.versioning import resolve_version
from oc8.api.deps import CurrentPrincipal, DbSession
from oc8.approvals import publish_created, raise_approval
from oc8.approvals.changed_system import told_of_changed_system
from oc8.audit import append_event
from oc8.audit.tool_calls import audit_tool_result, run_link, told_arguments
from oc8.authz.pdp import (
    Decision,
    Effect,
    classifies,
    required_right,
)
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.channels.replies import class_of_run
from oc8.chat.files_kb import chat_has_files
from oc8.chat.modes import mode_from_context, mode_refusal
from oc8.chat.temporary import in_temporary_chat
from oc8.config import get_settings
from oc8.connections.access import ConnectionRequired
from oc8.connections.causal import rights_chat_door
from oc8.connections.runtime_env import (
    McpLaunchEnv,
    integration_connections,
    listing_notice,
    pool_launch,
    run_mcp_env,
)
from oc8.connections.tool_connection import (
    CONNECTED_KEY,
    connections_of_context,
    disconnected_since,
    lost_a_connection,
    with_listed,
)
from oc8.connections.tool_denied import record_tool_denied, tool_denied
from oc8.connections.usable import department_connections
from oc8.data_rights.asker import record_text_author
from oc8.data_rights.decide import (
    DATA_RIGHTS,
    DataCheck,
    Reader,
    apply_check,
    check_data,
    login_key,
    lookups_allowed,
    no_access_text,
    no_connection,
    stored_reader,
)
from oc8.data_rights.touched import inherit_from_files, store_notes
from oc8.edition.tools import EditionOffer, edition_offer
from oc8.guardrails import lookup as guardrail_lookup
from oc8.guardrails import runtime as guardrail_runtime
from oc8.guardrails.card_rule import card_guardrail
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.runtime import GuardrailContext
from oc8.memory.policy import authorize_memory_write
from oc8.modelrouter import ToolCall
from oc8.observability import record_tool_phases
from oc8.previews.card import held_file_terms
from oc8.realtime.emit import (
    keep_off_the_feed,
    note_focus,
    publish_run_content,
    record_activity,
    works_for_run,
)
from oc8.records.approvals import note_approved_result
from oc8.records.links import enrich_and_remember, link_context, link_for, related_links
from oc8.records.registry import link_scope
from oc8.records.sources import number_records
from oc8.runtime.approval_resume import (
    call_target,
    claim_approval,
    live_decisions,
    rejection_text,
    runs_as_asked,
    told_why,
    waits_as_asked,
)
from oc8.runtime.cancellation import run_stop
from oc8.runtime.input_files import INPUT_PATH, fetch_command, fetched_input_name
from oc8.runtime.person import as_asked
from oc8.runtime.person_mark import without_marks
from oc8.runtime.run_context import append_card, merge_context
from oc8.skills.runtime import (
    LoadedSkill,
    instruction_block,
    load_assigned_skills,
    skill_tool_schemas,
)
from oc8.world import touches
from oc8.world.overview import overview_for, with_overview
from oc8.world.tool_schemas import MAP_TOOL_NAMES, offered_of
from oc8.world.tools import world_tools_for

logger = logging.getLogger(__name__)
router = APIRouter()

RUN_SCOPE = "run:"
PROTOCOL_VERSION = "2025-06-18"
SERVER_NAME = "oc8-tool-gateway"

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INTERNAL_ERROR = -32603


def _result(rpc_id: Any, payload: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rpc_id, "result": payload}


def _error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": without_marks(message)},
    }


def _tool_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    """An MCP tool result.

    A policy decision is reported HERE, as a tool result the model can read, never
    as a JSON-RPC error: a transport error looks like a broken server, and a harness
    responds by retrying or aborting instead of letting the model adapt.
    """
    return {"content": [{"type": "text", "text": without_marks(text)}], "isError": is_error}


async def _caller(
    db: DbSession, principal: CurrentPrincipal
) -> tuple[m.AgentRun, m.Agent, m.Department | None, list[m.McpConnection]]:
    """The run, agent, department and reachable connections behind this request.

    Identity comes from the token, never the payload: only a `kind=agent` token
    scoped to a run may drive tools. An operator token must not become a way to act
    on a tenant's systems while bypassing the operator API's own checks.
    """
    if principal.kind != "agent":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "tool gateway requires an agent token")
    run_id: uuid.UUID | None = None
    for scope in principal.scopes or []:
        if scope.startswith(RUN_SCOPE):
            try:
                run_id = uuid.UUID(scope[len(RUN_SCOPE) :])
            except ValueError:
                continue
            break
    if run_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "agent token is not scoped to a run")
    run = await db.get(m.AgentRun, run_id)
    if run is None or run.tenant_id != principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    if is_rehearsal(run):
        # A test run leaves no line in the activity feed.
        keep_off_the_feed(db)
    works_for_run(db, run.id)
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    dept = await db.get(m.Department, agent.department_id)
    return run, agent, dept, await _connections(db, run, dept)


async def _connections(
    db: DbSession, run: m.AgentRun, dept: m.Department | None
) -> list[m.McpConnection]:
    """Every system this run may reach now: without one disconnected since the
    run had it, which its id finds all the same (`note_connected`)."""
    found = await _reachable(db, run, dept)
    return [conn for conn in found if not disconnected_since(run.context, conn)]


async def _reachable(
    db: DbSession, run: m.AgentRun, dept: m.Department | None
) -> list[m.McpConnection]:
    """Every system this run may reach, not merely the first one.

    A list of pinned `mcp_connection_ids` wins: two (or more) logins the
    agent was assigned, none of which appear in the department fallback
    because a login is tenant-global. A single `mcp_connection_id` still
    wins over the department list: a delegation or an explicit "run against
    THIS connection" means exactly that. Everything else gets the
    department's connected systems -- all of them. The old `.limit(1)` here
    is why an agent set up with two systems silently saw one.
    """
    raw_ids = run.context.get("mcp_connection_ids")
    if isinstance(raw_ids, list) and raw_ids:
        bound = await connections_of_context(db, run.context)
        return await _with_integrations(db, run, dept, bound)
    if run.context.get("mcp_connection_id"):
        return await connections_of_context(db, run.context)
    if dept is None:
        return []
    # The same query `connections.usable` reports a system usable from: what
    # the builder offers is what a run gets.
    found = (await db.execute(department_connections(dept.id))).scalars().all()
    # Names are how a call is routed, so two connections cannot share one. The
    # older wins and the younger is dropped rather than silently swallowing the
    # other's tools -- a wrong-system write is worse than a missing tool.
    seen: dict[str, m.McpConnection] = {}
    for conn in found:
        if conn.name in seen:
            logger.warning(
                "department %s has two connections named %r; ignoring %s",
                dept.id,
                conn.name,
                conn.id,
            )
            continue
        seen[conn.name] = conn
    return await _with_integrations(db, run, dept, list(seen.values()))


async def _guardrails(
    db: DbSession, agent: m.Agent, pinned: Mapping[str, Any], dept: m.Department | None
) -> GuardrailContext:
    """The agent's guardrail rules for this request (`oc8.guardrails.runtime`):
    the run's pinned payload under the department frame as it is now -- the
    same context the in-process engine and the isolated runtime build."""
    return await guardrail_runtime.request_guardrail_context(
        db,
        tenant_id=agent.tenant_id,
        agent_id=agent.id,
        payload=pinned,
        frame=dept.frame if dept is not None else {},
        agent_threshold_eur=guardrail_runtime.threshold_of(agent.presentation),
    )


async def _with_integrations(
    db: DbSession, run: m.AgentRun, dept: m.Department | None, found: list[m.McpConnection]
) -> list[m.McpConnection]:
    """`found` plus the unbound connection of each enabled tool that needs no
    department setup (an OAuth integration in the user's context, a tool with
    an access row, a single organisation login) -- connections design."""
    agent = await db.get(m.Agent, run.agent_id)
    if agent is None or dept is None:
        return found
    pinned = await resolve_version(db, run, agent)
    policies = (await _guardrails(db, agent, pinned, dept)).assigned
    with as_asked(run, waits_as_asked(run.context)):
        return found + await integration_connections(
            db, agent=agent, policies=policies, have={c.name for c in found}, run=run
        )


async def _remember_routes(
    db: DbSession,
    run: m.AgentRun,
    routes: dict[str, Route],
    file_arguments: dict[str, list[Any]] | None = None,
    gate_specs: dict[str, dict[str, Any]] | None = None,
    conns: Sequence[m.McpConnection] = (),
    withheld: Mapping[str, list[str]] | None = None,
) -> None:
    """Keep the routing table on the run, so a CALL need not rediscover it.

    Discovery costs a subprocess per connection. Paying that on every tool call
    -- on top of the subprocess the call itself needs -- would double the cost
    of every action for the sake of a mapping that cannot change mid-run.

    Beside it, where each advertised tool takes a run file
    (`file_arguments`, encoded as `NeutralTool.file_arguments`): a call pins
    the files it names before it is decided (`_call_tool`).
    """
    await merge_context(
        db,
        run,
        {
            "tool_routes": {name: [r.connection, r.tool] for name, r in routes.items()},
            "tool_file_arguments": file_arguments or {},
            # Each advertised tool's input schema and annotations: a call is
            # tiered and its rule conditions resolved as the listing showed
            # the tool (`_gate_spec`), as the other runtimes do.
            "tool_gate_specs": gate_specs or {},
            # Which systems that record covers: a system down while listing
            # took no part in it, and its tools' files are not "none".
            "tool_file_connections": listed_connections(routes),
            # By connection, what it has and the run is not offered (`is_nobodys`).
            "tool_withheld": withheld or {},
            CONNECTED_KEY: with_listed(run.context, conns),
        },
    )


def _gate_spec(context: Mapping[str, Any], advertised: str) -> dict[str, Any]:
    """What the run's last listing recorded of the tool advertised as
    `advertised`: `inputSchema` and `annotations` (`_remember_routes`). Empty
    when unknown: the tool is then tiered by its scopes alone and every
    condition field may apply to it (doubt, never looser)."""
    specs = context.get("tool_gate_specs")
    spec = specs.get(advertised) if isinstance(specs, Mapping) else None
    if not isinstance(spec, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in ("inputSchema", "annotations"):
        if isinstance(spec.get(key), dict):
            out[key] = spec[key]
    return out


def listed_connections(routes: Mapping[str, Any]) -> list[str]:
    """The systems a listing covered: those whose tools it routes (`Route` or
    the stored `[connection, tool]` pair)."""
    names = {
        r.connection if isinstance(r, Route) else str(r[0])
        for r in routes.values()
        if isinstance(r, Route) or (isinstance(r, list) and len(r) == 2)
    }
    return sorted(names)


def _remembered_file_paths(
    context: Mapping[str, Any], advertised: str, connection: str | None = None
) -> list[FilePath] | None:
    """Where the tool the model called as `advertised` takes a run file, as
    the run's last listing recorded it in `context` -- None when that is not
    known, which is not "takes no file": no record at all (a listing from
    before file references), or a record that did not cover `connection`
    (the tool's system was down, or not yet connected, when it was listed)."""
    remembered = context.get("tool_file_arguments")
    covered = context.get("tool_file_connections")
    if not isinstance(remembered, dict) or not isinstance(covered, list):
        return None
    if connection is not None and connection not in covered:
        return None
    return decode_file_paths(remembered.get(advertised))


def _unknown_file_arguments(advertised: str) -> str:
    """The refusal of a call whose file arguments could not be told even
    after listing the tools again: decided unpinned, it could name a file by
    whatever carries its name when it runs."""
    return (
        f"oc8 could not tell which of its arguments take a file, so {advertised!r} "
        "was not called. List the tools again and retry."
    )


async def _unknown_files_reason(
    db: DbSession, run: m.AgentRun, conn: m.McpConnection | None, tool: str, advertised: str
) -> str:
    """Why a call whose file arguments are unknown is refused: its system's
    account needing a connection, when that is why it could not be listed
    (the person can act on that; it is recorded for the "connect" call to
    action, as a dispatch records it), else `_unknown_file_arguments`."""
    if conn is not None:
        try:
            await _env(conn, db, run, tool=tool)
        except ConnectionRequired as exc:
            return str(exc)
        except Exception:  # any other failure: the generic refusal says enough
            pass
    return _unknown_file_arguments(advertised)


async def _routes(
    db: DbSession,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conns: list[m.McpConnection],
) -> dict[str, Route]:
    """The run's routing table, discovering it only if nothing recorded it yet.

    A harness lists tools before calling them, so the cached path is the normal
    one. The fallback exists because "the model called a tool we never
    advertised" must fail as an unknown tool, not as a missing table.
    """
    cached = run.context.get("tool_routes")
    # A table kept without where its tools take a file was listed before file
    # references existed: listed again, so a call's files are pinned and
    # checked (`_call_tool`) instead of passed on by whatever name they carry.
    # Likewise a table kept without the tools' gate specs was listed before
    # the upgrade: listed again, so a call is tiered with its annotations.
    if (
        isinstance(cached, dict)
        and cached
        and (
            # Nothing left to list: what the run was offered stays known.
            not conns
            or (
                isinstance(run.context.get("tool_file_arguments"), dict)
                and isinstance(run.context.get("tool_file_connections"), list)
                and isinstance(run.context.get("tool_gate_specs"), dict)
            )
        )
    ):
        return {
            str(name): Route(str(pair[0]), str(pair[1]))
            for name, pair in cached.items()
            if isinstance(pair, list) and len(pair) == 2
        }
    await _list_tools(db, run=run, agent=agent, dept=dept, conns=conns)
    cached = run.context.get("tool_routes")
    return (
        {
            str(name): Route(str(pair[0]), str(pair[1]))
            for name, pair in cached.items()
            if isinstance(pair, list) and len(pair) == 2
        }
        if isinstance(cached, dict)
        else {}
    )


def _cfg(conn: m.McpConnection | None) -> dict[str, Any]:
    return conn.config if conn is not None and isinstance(conn.config, dict) else {}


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
    cfg = _cfg(conn)
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is not None and isinstance(manifest_conn.scopes, dict):
        return manifest_conn.scopes
    return conn.scopes if isinstance(conn.scopes, dict) else None


def _manifest_guardrail_attributes(conn: m.McpConnection | None) -> list[dict[str, Any]]:
    """This connection's declared `GuardrailAttribute`s (see `capas/manifest.py`),
    resolved the same way `_manifest_scopes` resolves scopes -- a live tool
    call needs the plugin's own attribute catalog to know which named,
    typed values it may extract for a `Condition` (`authz/pdp.py`) to
    evaluate. Empty for a connection with no matching manifest."""
    if conn is None:
        return []
    cfg = _cfg(conn)
    manifest_conn = resolve_tool_pack_connection(
        str(cfg.get("_plugin_name", "")), str(cfg.get("_connection_key", ""))
    )
    if manifest_conn is None:
        return []
    return [
        {"key": a.key, "datatype": a.datatype, "tools": a.tools, "extract": a.extract}
        for a in manifest_conn.guardrail_attributes
    ]


async def _env(
    conn: m.McpConnection,
    db: DbSession,
    run: m.AgentRun,
    *,
    tool: str | None = None,
    listing: bool = False,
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
            record=not is_rehearsal(run),
        )


# ------------------------------------------------------------------ initialize


async def _initialize_result(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conns: list[m.McpConnection],
) -> dict[str, Any]:
    """The handshake. A tool the run cannot list for an admin's
    configuration error (an incomplete or ambiguous login) is named in the
    server's `instructions`, one line each in the words a call would raise
    -- the runtime puts them in the model's context, so the tool does not
    vanish without a word. Resolved without starting any bridge."""
    result: dict[str, Any] = {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
    }
    pinned = await resolve_version(db, run, agent)
    policies = (await _guardrails(db, agent, pinned, dept)).assigned
    lines: list[str] = []
    for conn in conns:
        policy = policies.get(conn.name)
        if policy is None or not policy.enabled:
            continue
        notice = await listing_notice(db, run=run, conn=conn)
        if notice is not None:
            lines.append(str(notice))
    if lines:
        result["instructions"] = "\n".join(lines)
    return result


# ------------------------------------------------------------------ tools/list


async def _edition_offer(
    db: DbSession, run: m.AgentRun, routes: Mapping[str, Route], skills: Sequence[LoadedSkill]
) -> EditionOffer:
    """The run's edition offer. The agent's own names are taken: every MCP
    route, advertised and real, and every skill tool."""
    taken = set(routes) | {r.tool for r in routes.values()} | {s.tool_name for s in skills}
    return await edition_offer(
        run.tenant_id,
        door=await rights_chat_door(db, run),
        taken=taken,
        chat_mode=mode_from_context(run.context),
    )


async def _list_tools(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conns: list[m.McpConnection],
) -> list[dict[str, Any]]:
    """The tools this agent may actually use, in MCP shape, across every system.

    Filtered by the frame rather than advertised wholesale: offering a tool whose
    every call would be denied only invites the model to waste turns on it -- the
    same reasoning as withholding delegate_task from a non-lead. The frame is
    read PER CONNECTION, so a department can grant one system and withhold
    another.

    The agent's side of the intersection (narrowing, team-lead flag) is the
    run's PINNED version, not the live row: this is called on every
    `tools/list`, and a mid-run edit must not change what a running run is
    offered. The frame stays live on purpose -- it is the tenant's ceiling.
    """
    pinned = await resolve_version(db, run, agent)
    guardrails = await _guardrails(db, agent, pinned, dept)
    policies = guardrails.assigned
    chat_mode = mode_from_context(run.context)
    if chat_mode is not None and not chat_mode.allows_tools:
        # /ask and /summarise take no tools at all -- returning early also
        # skips launching every MCP server just to throw the list away.
        return []

    allowed: dict[str, list[Any]] = {}
    withheld: dict[str, list[str]] = {}
    for conn in conns:
        policy = policies.get(conn.name)
        if policy is None or not policy.enabled:
            continue
        scopes = _manifest_scopes(conn)
        cfg = _cfg(conn)
        try:
            # INSIDE the guard, not before it: resolving the environment can now
            # fail on its own (an OAuth-backed connection mints a token here, so
            # an Azure blip or a revoked consent raises), and outside the try
            # that failure would take the whole list down -- which is exactly the
            # incident the except below was written for.
            launch = await _env(conn, db, run, listing=True)
            # Built by `pool_launch`, as every call is: the pool keys a session
            # on the whole launch, so a listing must name the session a call
            # of the same launch uses. It also wraps the command in the
            # connection's `requirements` overlay -- without that the overlay
            # reached the in-process engine and the Test-connection button but
            # not the actual run: green test, ModuleNotFoundError agent.
            discovered = await mcp_pool.tools(conn.id, **pool_launch(conn, launch))
        except Exception:
            # One unreachable system must not take the whole list with it. It did:
            # the exception escaped tools/list, the bridge registered with ZERO
            # tools, and the agent lost its MEMORY, its KNOWLEDGE and every SKILL
            # -- none of which have anything to do with the system that was down.
            # Observed live 2026-07-30: a stdio server that exits at startup
            # ("MCPError: Connection closed") left an agent answering "no tool is
            # available to me", which reads like a configuration mistake and is
            # not one.
            #
            # Skipped rather than reported as a tool: an agent cannot repair a
            # connection, and a fake tool that only ever errors would spend its
            # steps. The operator learns from this log line and the connection's
            # own health, which is where an unreachable system belongs.
            logger.warning(
                "connection %s (%s) offers no tools right now; the rest stay available",
                conn.name,
                conn.id,
                exc_info=True,
            )
            continue
        allowed[conn.name] = [
            t
            for t in discovered
            # The gate's own checks (oc8.guardrails.runtime.offers): one rule
            # for what is offered and what is let through.
            if guardrail_runtime.offers_listed(
                guardrails,
                connection=conn.name,
                tool=t.name,
                scopes=scopes,
                config=cfg,
                annotations=getattr(t, "annotations", None),
            )
            # Scopes are known HERE (unlike in offered_tools), so a read-only
            # mode's writing tools are withheld rather than offered-then-denied.
            and mode_refusal(
                chat_mode, t.name, tool_scopes=scopes, connection_tool=True, core=False
            )
            is None
        ]
        offered = {t.name for t in allowed[conn.name]}
        withheld[conn.name] = [t.name for t in discovered if t.name not in offered]

    # Built from what the agent may ACTUALLY use: a tool the frame withholds on
    # one system must not force the other system's identical tool to be
    # advertised qualified, when from the model's side there is no ambiguity.
    routes = build_routes(
        {name: [t.name for t in tools] for name, tools in allowed.items()},
        reserved=CONTROL_TOOL_NAMES,
    )
    by_route = {(r.connection, r.tool): advertised for advertised, r in routes.items()}
    await _remember_routes(
        db,
        run,
        routes,
        {
            by_route[(conn_name, tool.name)]: list(tool.file_arguments)
            for conn_name, tools in allowed.items()
            for tool in tools
            if getattr(tool, "file_arguments", None)
        },
        {
            by_route[(conn_name, tool.name)]: {
                "inputSchema": tool.parameters,
                "annotations": getattr(tool, "annotations", None),
            }
            for conn_name, tools in allowed.items()
            for tool in tools
        },
        conns=conns,
        withheld=withheld,
    )

    out: list[dict[str, Any]] = []
    for conn_name, tools in allowed.items():
        for tool in tools:
            out.append(
                {
                    "name": by_route[(conn_name, tool.name)],
                    "description": tool.description,
                    # MCP calls it inputSchema; the neutral type calls it parameters.
                    "inputSchema": tool.parameters or {"type": "object", "properties": {}},
                }
            )

    # Core tools a container-run agent may use. REQUEST_DECISION, SEARCH_KNOWLEDGE,
    # SEARCH_MEMORY and MEMORY_WRITE record and return -- they never suspend the
    # caller -- so they were always safe to advertise. ASK_USER used to be refused
    # here for the same reason the lifecycle tools still are (see the
    # CONTROL_TOOL_NAMES catch-all in _call_tool): MCP had no vocabulary for
    # suspending a run. It does now -- _call_tool's own ASK_USER branch gives it
    # real park-and-resume semantics (WAITING_FOR_INPUT, same as an approval), so
    # it is advertised like any other core tool. Withholding any of these would
    # mean the only agents able to hand a decision to a human are the ones NOT
    # running in a container -- that is, not the ones doing the work.
    note_tool = OWN_NOTE_WRITE if agent.is_tenant_assistant else MEMORY_WRITE
    core = [
        REQUEST_DECISION,
        SEARCH_KNOWLEDGE,
        SEARCH_MEMORY,
        note_tool,
        RENDER_COMPONENT,
        SUGGEST_REPLIES,
    ]
    # A temporary chat keeps no notes (offered_tools' temporary_chat); the
    # dispatch refuses the call as well.
    if await in_temporary_chat(db, run.context):
        core.remove(note_tool)
    # A read of what the member pinned to this chat turn -- only when the
    # turn's manifest lists something readable (offered_tools' has_context).
    if has_readable_context(run.context):
        core.append(READ_CONTEXT)
    # The files of the turn's own chat, when it has a base for them
    # (offered_tools' has_chat_files); who may use them is decided per call.
    if await chat_has_files(db, run.context):
        core.extend(CHAT_FILE_TOOLS)
    # What the map has for whoever this run asks for (offered_tools' world_tools).
    of_map = await world_tools_for(db, run=run, agent=agent)
    core.extend(offered_of(of_map))
    # Withheld from the tenant Assistant specifically, mirroring
    # control_tools.offered_tools' own reasoning: a park only WORKS if
    # something can answer it, and Telegram free text -- one of the
    # Assistant's own doors -- has no reply-to-a-clarification path at all.
    if not agent.is_tenant_assistant:
        core.append(ASK_USER)
        # Records and returns like REQUEST_DECISION; never the Assistant's
        # (offered_tools, and `agent.notify_owner` refuses it as well).
        core.append(NOTIFY_OWNER)
    if pinned["is_team_lead"]:
        # Same argument as REQUEST_DECISION above, one step further. delegate_task
        # was withheld here as a lifecycle tool, but it is not one: it creates a
        # run for SOMEBODY ELSE and returns a sentence -- it never suspends the
        # caller (unlike ask_user, which now parks the caller itself, above).
        # Withholding it meant a team lead could only delegate when NOT running
        # in a container, i.e. never in the mode this system actually runs.
        # Observed live 2026-07-29: an accepted handoff put an order on a lead,
        # and she "delegated" by writing the sub-tasks in prose, because the
        # tool she was told to call was not on her list. Withheld from a
        # non-lead for the reason above: every call would be denied.
        core.append(DELEGATE_TASK)
    core = [t for t in core if mode_refusal(chat_mode, t.name, tool_scopes=None) is None]
    for core_tool in core:
        out.append(
            {
                "name": core_tool.name,
                "description": core_tool.description,
                "inputSchema": core_tool.parameters,
            }
        )

    # The edition tools this tenant is entitled to on this door, in this mode
    # -- never one that would shadow the agent's own tools. _call_tool
    # recomputes the same offer and refuses whatever is not on it.
    assigned = await load_assigned_skills(db, agent=agent, tenant_id=run.tenant_id, pinned=pinned)
    edition = await _edition_offer(db, run, routes, assigned)
    for edition_tool in edition.neutral_tools():
        out.append(
            {
                "name": edition_tool.name,
                "description": edition_tool.description,
                "inputSchema": edition_tool.parameters or {"type": "object", "properties": {}},
            }
        )

    # The agent's own skills, on the same footing as the connection's tools.
    # Skills activate ON DEMAND -- the preamble hands out a catalogue and tells
    # the agent to call the named tool to load the procedure -- so a skill that
    # is never advertised here can never be loaded by a container-run agent, and
    # the rules inside it never apply to anything. Observed live: the helpdesk
    # agent promised a customer a refund its own skill forbids, with
    # `active_skill_ids` empty because there had been nothing to call.
    for schema in skill_tool_schemas(assigned):
        out.append(
            {
                "name": schema.name,
                "description": schema.description,
                "inputSchema": schema.parameters,
            }
        )
    return out


# ------------------------------------------------------------------ tools/call


async def _rebind_tenant(db: DbSession, tenant_id: uuid.UUID) -> None:
    """Re-pin the RLS GUC after a commit inside a request.

    `tenant_session` pins the tenant transaction-locally (`is_local=true`), so a
    commit in the middle of a request drops it and every later statement runs
    unbound -- where RLS fails closed and silently sees nothing. Same trap as the
    mid-run commit in runtime/isolated.py.
    """
    await db.execute(
        text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
    )


async def _stop_for_blast_radius(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    entity: str,
    ref: str,
    touched: int,
    limit: int,
) -> dict[str, Any]:
    """Stop a run that is reaching further than a run should, and tell a human.

    Parked rather than failed, using the same marker the approval gate uses: the
    adapter tears the container down within seconds, and a colleague who finds
    the work legitimate can let it continue. A hard failure would make a false
    positive expensive and a real attack no less visible.
    """
    ar = await raise_approval(
        db,
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        task_id=run.task_id,
        action_type="blast_radius",
        title=f"{agent.name} changed {touched} records in one run",
        detail=blast_alarm(agent.name, touched, limit, entity, ref),
        payload={
            **{"entity": entity, "record": ref, "touched": touched, "limit": limit},
            **(await class_of_run(db, run)),
        },
    )
    await db.refresh(run, ["context"], with_for_update=True)
    marker = (run.context or {}).get("isolated_result") or {}
    # A call that already waits for a person keeps its marker: their decision wakes the
    # run, and none does for this stop.
    if marker.get("status") != "waiting_for_approval":
        await merge_context(
            db,
            run,
            {
                "isolated_result": {
                    "status": "waiting_for_approval",
                    "stopped_for": "blast_radius",
                    "output": blast_alarm(agent.name, touched, limit, entity, ref),
                }
            },
        )
    await db.commit()
    await _rebind_tenant(db, run.tenant_id)
    await publish_created(db, ar)
    return _tool_result(blast_refusal(touched, limit), is_error=True)


async def _run_task(db: DbSession, run: m.AgentRun, *, no_task: str) -> m.Task | dict[str, Any]:
    """The task a core or edition tool runs against, or the tool result that
    refuses the call (`no_task` when the run has none)."""
    if run.task_id is None:
        return _tool_result(no_task, is_error=True)
    task = await db.get(m.Task, run.task_id)
    if task is None:
        return _tool_result("ERROR: task not found", is_error=True)
    return task


def advertised_as(context: Mapping[str, Any], connection: str, tool: str) -> str:
    """The name the run's last listing advertised `tool` of `connection`
    under (`tool_routes`); the tool's own name without a routing table."""
    routes = context.get("tool_routes")
    if isinstance(routes, Mapping):
        for name, pair in routes.items():
            if isinstance(pair, list) and pair == [connection, tool]:
                return str(name)
    return tool


async def pool_record_values(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection | None,
    guardrails: GuardrailContext,
    tool: str,
    arguments: dict[str, Any],
    tier: RiskTier,
    value_spec: dict[str, Any] | None,
    attribute_specs: Sequence[dict[str, Any]],
    annotations_of: guardrail_lookup.AnnotationsOf,
    data_check: DataCheck,
    asked: bool = False,
) -> Mapping[tuple[str, str], FieldValue]:
    """What the agent's rules in effect compare of the record a connection
    call acts on, read before the call is decided (`oc8.guardrails.lookup`)
    through the connection's pooled session -- the one the call itself uses
    -- with the read tool's own account. No read at all when no rule reads a
    record for the call, or the run's mode refuses it anyway. Audited once
    per call; nothing read is returned to the model, kept as a run file or
    written to the transcript. Shared by the gateway and the isolated
    runtime's `/tool` and held re-run.
    `value_spec` and `attribute_specs` are the ones the call itself is gated
    with, so a read is gated alike. `data_check`: the call's own data rights
    check; what the asking person may not see is not read for a rule either.
    `asked`: the call `runs_as_asked`, and so does what is read to decide it."""
    if conn is None or agent.is_tenant_assistant or data_check.refusal is not None:
        return NO_RECORD_VALUES
    scopes = _manifest_scopes(conn)
    if mode_withholds(mode_from_context(run.context), tool, tool_scopes=scopes):
        # Refused by the run's mode whatever the record says.
        return NO_RECORD_VALUES
    right = required_right(tool, scopes)
    cfg = _cfg(conn)
    plan = guardrail_lookup.planned_reads(
        guardrails,
        connection=conn.name,
        tool=tool,
        tier=tier,
        right=right,
        arguments=arguments,
        config=cfg,
    )
    if not plan or not await lookups_allowed(
        db,
        data_check,
        agent=agent,
        conn=conn,
        reads=guardrail_lookup.read_requests(plan),
    ):
        return NO_RECORD_VALUES
    # Each read's launch environment is resolved here, on this request's
    # session, before any read starts: a read cut off at its deadline is
    # abandoned, and must not be left holding the session. Asks nobody for an
    # account (`record=False`): a read without one is doubt.
    launches: dict[str, McpLaunchEnv | None] = {}
    for item in plan:
        cp = item.path
        if cp.read_tool in launches or not isinstance(
            guardrail_lookup.read_request(cp, item.arguments), guardrail_lookup.ReadRequest
        ):
            continue
        try:
            with as_asked(run, asked):
                launch = await run_mcp_env(db, run=run, conn=conn, tool=cp.read_tool, record=False)
            launches[cp.read_tool] = launch if data_check.covers(launch.identity.login) else None
        except Exception as exc:
            logger.warning(
                "guardrail lookup on %s has no launch environment: %s",
                conn.name,
                type(exc).__name__,
            )
            launches[cp.read_tool] = None

    async def _read(read_tool: str, read_arguments: dict[str, Any]) -> str:
        launch = launches.get(read_tool)
        if launch is None:
            raise RuntimeError("no launch environment for the lookup")
        return await mcp_pool.call(
            conn.id,
            tool=read_tool,
            arguments=read_arguments,
            # No run files: binary content of a read is never kept.
            files=None,
            # A lookup only reads: retried when throttled.
            read=True,
            system=conn.name,
            **pool_launch(conn, launch),
        )

    values, results = await guardrail_lookup.resolve_record_facts(
        guardrails,
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        connection=conn.name,
        tool=tool,
        tier=tier,
        right=right,
        arguments=arguments,
        scopes=scopes,
        config=cfg,
        annotations_of=annotations_of,
        value_spec=value_spec,
        attribute_specs=attribute_specs,
        call_read=_read,
    )
    await guardrail_lookup.audit_lookups(
        db,
        results,
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        run_id=run.id,
        connection=conn.name,
        tool=tool,
    )
    return values


def _authorize_unbound(
    agent: m.Agent,
    tc: ToolCall,
    *,
    run: m.AgentRun,
    frame: dict[str, Any],
    narrowing: dict[str, Any],
    pinned: Mapping[str, Any],
    skill_tool_names: frozenset[str],
    edition: EditionOffer,
    guardrails: GuardrailContext,
) -> Decision:
    """The PEP for a tool that belongs to no connection (delegate_task, an
    edition tool): no scopes and no connection key -- the checks that matter
    for it (self, real id, depth; the edition offer) are inside _authorize.
    No lookup: it belongs to no connection, so no record field applies."""
    return _authorize(
        agent,
        tc,
        frame=frame,
        guardrails=guardrails,
        tier=classify_tier(
            tc.name, scopes=None, config={}, annotations=None, arguments=tc.arguments
        ),
        input_schema=None,
        skill_tool_names=skill_tool_names,
        delegation_depth=int(run.context.get("delegation_depth", 0)),
        narrowing=narrowing,
        is_team_lead=bool(pinned["is_team_lead"]),
        tool_scopes=None,
        connection_key=None,
        chat_mode=mode_from_context(run.context),
        edition_offer=edition,
    )


async def _audit_result(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    tool: str,
    ok: bool,
    started: float | None = None,
    duration_ms: int = 0,
) -> None:
    """The `tool.result` event of a call this gateway dispatched (spec §5.7)."""
    if started is not None:
        duration_ms = int((time.monotonic() - started) * 1000)
    await audit_tool_result(
        db,
        tenant_id=run.tenant_id,
        agent_id=agent.id,
        tool=tool,
        link=run_link(run.id, run.context),
        connection=conn.name,
        ok=ok,
        duration_ms=duration_ms,
        originating_operator=run.context.get("originating_operator"),
    )


async def _call_tool(
    db: DbSession,
    *,
    run: m.AgentRun,
    agent: m.Agent,
    dept: m.Department | None,
    conns: list[m.McpConnection],
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    #: Where a forwarded call's time went, for `oc8.tool.call.duration`
    #: (the gateway writes no live-log row).
    clock = PhaseClock()
    frame = dept.frame if dept is not None else {}
    #: The name the model called the tool by: what `tools/list` recorded
    #: its file arguments under.
    advertised = name
    # The agent's behavioural config for THIS run: the version pinned at
    # intake, never the live row -- otherwise a narrowing tightened (or
    # loosened) between two tool calls changes what the same run may do.
    # Resolved once, beside the frame, which alone stays a live read.
    pinned = await resolve_version(db, run, agent)
    narrowing: dict[str, Any] = pinned["narrowing"] or {}
    guardrails = await _guardrails(db, agent, pinned, dept)
    # Which system this call belongs to, and what it is called THERE. Every
    # seam below -- the right classification, the value, the record, whether it
    # reaches a person -- belongs to that connection and to no other, which is
    # exactly what a single per-run connection could not express.
    conn: m.McpConnection | None = None
    routes: dict[str, Route] = {}
    route: Route | None = None
    #: The route rewrote the name (`<connection>.ask_user` -> `ask_user`): the model
    #: named a CONNECTION's tool, whatever core tool shares its real name. It
    #: skips every core branch below and is decided by the frame like any
    #: other tool of that connection -- never by the core tool's allowance.
    routed = False
    #: The name the model called, before a route rewrites it.
    advertised = name
    #: A test run (agent/rehearsal.py): only provably read-only calls run; the
    #: rest is answered with a simulated result, after the policy decision (a
    #: denial stays a denial) and before an approval is raised or a call made.
    rehearsal = is_rehearsal(run)

    def _rehearse(
        *,
        edition_call: bool = False,
        skill: bool = False,
        tier: Callable[[], str] = lambda: "read",
        needs_approval: bool = False,
    ) -> Simulated | None:
        if not rehearsal:
            return None
        return decide_dispatch(
            advertised,
            edition=edition_call,
            skill=skill,
            tier=tier,
            needs_approval=needs_approval,
        )

    #: No route names the tool, and a system it may have been meant for is gone:
    #: it does not go to the one that is left.
    lost = False
    if conns or run.context.get("tool_routes"):
        routes = await _routes(db, run, agent, dept, conns)
        route = resolve(name, routes)
        if route is not None:
            conn = next((c for c in conns if c.name == route.connection), None)
            routed = route.tool != name
            name = route.tool
        else:
            conn = conns[0] if len(conns) == 1 else None
    if (
        route is None
        and name not in CONTROL_TOOL_NAMES
        and await lost_a_connection(db, run.context)
    ):
        conn, lost = None, True
    cfg = _cfg(conn)
    value_spec = cfg.get("value_spec") if isinstance(cfg.get("value_spec"), dict) else None
    focus_spec = cfg.get("focus_spec") if isinstance(cfg.get("focus_spec"), dict) else None
    outward_tools = cfg.get("outward_tools") if isinstance(cfg.get("outward_tools"), list) else None
    scopes = _manifest_scopes(conn)
    if conn is not None and scopes is None:
        warn_unclassified_connection(conn.id, conn.name)

    assigned = await load_assigned_skills(db, agent=agent, tenant_id=run.tenant_id, pinned=pinned)
    skill_tool_names = frozenset(s.tool_name for s in assigned)
    active_ids = {str(s) for s in run.context.get("active_skill_ids", [])}
    active = [s for s in assigned if str(s.skill_version_id) in active_ids]
    edition = await _edition_offer(db, run, routes, assigned)

    core_call = not routed and (name in CONTROL_TOOL_NAMES or name in skill_tool_names)
    if core_call:
        # Before ask_user's and memory_write's own branches, which never asked:
        # a mode is not enforced by hiding a tool from tools/list, since a
        # harness may hold an older list.
        mode_denial = mode_refusal(
            mode_from_context(run.context),
            name,
            # A skill only loads a procedure -- a read, as in `authorize`.
            tool_scopes={"read": [name]} if name in skill_tool_names else None,
        )
        if mode_denial is not None:
            return _tool_result(f"ERROR: {mode_denial}", is_error=True)

    if core_call and name in skill_tool_names:
        if (sim := _rehearse(skill=True)) is not None:
            return _tool_result(sim.output)
        skill = next(s for s in assigned if s.tool_name == name)
        if skill in active:
            # The procedure again -- same reasoning as in control_tools.py.
            return _tool_result(
                f"Skill '{skill.name}' is already active. Its procedure:\n\n"
                f"{instruction_block(skill)}"
            )
        await merge_context(
            db,
            run,
            {"active_skill_ids": sorted(active_ids | {str(skill.skill_version_id)})},
        )
        await append_event(
            db,
            tenant_id=run.tenant_id,
            actor_type="agent",
            actor_id=agent.id,
            category="tool_action",
            action="skill.invoked",
            resource={
                "skill_id": str(skill.skill_id),
                "skill_version_id": str(skill.skill_version_id),
                "agent_id": str(agent.id),
            },
        )
        await record_activity(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            status="info",
            message=f"Skill activated: {skill.name}",
        )
        # The procedure IS the tool result -- same reasoning as the in-process
        # path in control_tools.py: a mid-conversation system message is rejected
        # outright by strict backends, so there must be no extra message to place.
        return _tool_result(
            f"Skill '{skill.name}' activated. Follow this procedure:\n\n{instruction_block(skill)}"
        )

    if core_call and name == ASK_USER.name:
        if (sim := _rehearse()) is not None:
            # Nobody answers during a test run; the run is never parked.
            return _tool_result(sim.output)
        from oc8.chat.questions import (
            QuestionError,
            is_plain,
            parse_questions,
            questions_to_json,
            render_questions_text,
        )

        try:
            questions = parse_questions(arguments)
        except QuestionError as exc:
            # Same guard as control_tools.py: a malformed or empty question is a
            # model error, never a park a human would stare at.
            return _tool_result(f"ERROR: {exc}", is_error=True)
        question = render_questions_text(questions)
        parked: dict[str, Any] = {"status": "waiting_for_input", "output": question}
        if not is_plain(questions):
            # Structured questions (spec §4.1) ride beside the readable text.
            parked["questions"] = questions_to_json(questions)
        # ONLY the park marker -- structurally identical to the
        # REQUIRE_APPROVAL branch below (write the marker, commit, rebind,
        # publish, return a readable "parked, do not retry" error) and, like
        # it, deliberately performing NO state transition of its own.
        #
        # This used to also call request_clarification() here, which itself
        # does the RUNNING -> WAITING_FOR_INPUT transition. That double-books
        # the park: the adapter sees this marker, returns
        # RunResult(status="waiting_for_input"), and executor.py's generic
        # handling for that status calls request_clarification() a SECOND
        # time on a run already IN waiting_for_input -- a transition
        # runtime/states.py does not allow (WAITING_FOR_INPUT's legal
        # successors are QUEUED/RUNNING/FAILED), so it raises and rolls the
        # executor's whole transaction back.
        #
        # executor.py's call is the ONE place a Clarification row and that
        # transition are created, and every other runtime already depends on
        # it: nanoclaw recognises its harness's native ask_user_question
        # client-side and never touches /mcp at all, and the in-process
        # engine's ASK_USER control tool (control_tools.py) likewise only
        # returns ControlOutcome(suspend="waiting_for_input") without
        # creating anything itself. This branch now behaves the same way.
        # Merged in SQL, not read-modify-written in Python: the harness plugin
        # commits its own session id into this same column while this request is
        # in flight (see cli_harness/session_state.py), and a whole-object write
        # built from a snapshot taken at the top of the request would silently
        # revert it -- the next resume leg would then resume the wrong session
        # or none at all.
        await merge_context(
            db,
            run,
            {"isolated_result": parked},
        )
        await db.commit()
        await _rebind_tenant(db, run.tenant_id)
        return _tool_result(
            "This question needs the operator. The run is parked; it continues "
            "once they answer. Do not retry and do not work around it.",
            is_error=True,
        )

    if core_call and name in (
        REQUEST_DECISION.name,
        NOTIFY_OWNER.name,
        SEARCH_KNOWLEDGE.name,
        SEARCH_MEMORY.name,
        MEMORY_WRITE.name,
        DELEGATE_TASK.name,
        RENDER_COMPONENT.name,
        SUGGEST_REPLIES.name,
        READ_CONTEXT.name,
        SEARCH_CHAT_FILES.name,
        READ_CHAT_FILE.name,
        *MAP_TOOL_NAMES,
    ):
        task = await _run_task(
            db,
            run,
            no_task=(
                "ERROR: this run has no task, so no notification can be sent from it; "
                "put the message in your answer"
                if name == NOTIFY_OWNER.name
                else "ERROR: this run has no task to attach a decision to"
            ),
        )
        if not isinstance(task, m.Task):
            return task

        # Reading and asking change nothing outside oc8, so they are allowed
        # outright -- knowledge and memory carry their own grant checks inside.
        # WRITING memory does not: the tier policy is the whole protection there
        # (§10.1), so it is evaluated properly rather than waved through, and a
        # company-tier write comes back as REQUIRE_APPROVAL.
        core_tc = ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments)
        if name == MEMORY_WRITE.name:
            core_decision = authorize_memory_write(
                frame,
                narrowing,
                str(arguments.get("tier", "")),
                personal_only=agent.is_tenant_assistant,
            )
        elif name == DELEGATE_TASK.name:
            # Not waved through: _authorize is where "not yourself", "a real
            # agent id" and the depth limit live, and the limit is the only thing
            # standing between a lead and a delegation loop.
            core_decision = _authorize_unbound(
                agent,
                core_tc,
                run=run,
                frame=frame,
                narrowing=narrowing,
                pinned=pinned,
                skill_tool_names=skill_tool_names,
                edition=edition,
                guardrails=guardrails,
            )
        else:
            mode_denial = mode_refusal(mode_from_context(run.context), name, tool_scopes=None)
            core_decision = (
                Decision(Effect.DENY, mode_denial)
                if mode_denial is not None
                else Decision(Effect.ALLOW)
            )
        if core_decision.effect is Effect.DENY:
            # Defence in depth: the tool was withheld from tools/list above, so
            # a call arriving here means a harness cached an older list.
            return _tool_result(f"ERROR: {core_decision.reason or 'denied'}", is_error=True)
        if (
            sim := _rehearse(needs_approval=core_decision.effect is Effect.REQUIRE_APPROVAL)
        ) is not None:
            return _tool_result(sim.output)
        outcome = await execute_control_tool(
            db,
            tenant_id=run.tenant_id,
            agent=agent,
            task=task,
            tc=core_tc,
            decision=core_decision,
            assigned_skills=assigned,
            active_skills=active,
            mcp_conn=conn,
            originating_operator=run.context.get("originating_operator"),
            run_id=run.id,
            pinned=pinned,
        )
        assert outcome is not None
        if outcome.contains_restricted:
            # The LLM gateway reads this off the run for every later completion,
            # so the router refuses a cloud model or fallback for it.
            await merge_context(db, run, {"contains_restricted": True})
        if outcome.pending_run is not None:
            # The sub-run exists but nothing is listening for it yet: publishing
            # from here would race the commit, and an entry on the stream whose
            # row is not yet visible is a run a worker picks up and cannot find.
            # So it rides out on the run's context and the runtime hands it to
            # the executor, which publishes after committing -- the same route
            # the other isolated runtime already uses.
            await merge_context(
                db,
                run,
                {
                    "pending_runs": [
                        *run.context.get("pending_runs", []),
                        str(outcome.pending_run),
                    ]
                },
            )
        if outcome.rendered_component is not None:
            # Durable copy first, as in `internal_agent`: the event below reaches only
            # whoever looks right now, and the reply takes its cards from the run.
            await append_card(db, run, outcome.rendered_component)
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
                    "data": {"run_id": str(run.id), **outcome.rendered_component},
                    "source": f"oc8/run/{run.id}",
                },
            )
        return _tool_result(outcome.output, is_error=outcome.output.startswith("ERROR"))

    if route is None and edition.claims(name):
        # An edition tool: decided by the PEP against this run's offer, then
        # gated again (offer, entitlement, tenant) and audited by the
        # dispatcher. Never routed to a connection.
        edition_task = await _run_task(db, run, no_task=f"ERROR: unknown tool {name!r}")
        if not isinstance(edition_task, m.Task):
            return edition_task
        edition_tc = ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments)
        edition_decision = _authorize_unbound(
            agent,
            edition_tc,
            run=run,
            frame=frame,
            narrowing=narrowing,
            pinned=pinned,
            skill_tool_names=skill_tool_names,
            edition=edition,
            guardrails=guardrails,
        )
        if (
            edition_decision.effect is not Effect.DENY
            and (
                sim := _rehearse(
                    edition_call=True,
                    needs_approval=edition_decision.effect is Effect.REQUIRE_APPROVAL,
                )
            )
            is not None
        ):
            return _tool_result(sim.output)
        edition_outcome = await execute_control_tool(
            db,
            tenant_id=run.tenant_id,
            agent=agent,
            task=edition_task,
            tc=edition_tc,
            decision=edition_decision,
            assigned_skills=assigned,
            active_skills=active,
            mcp_conn=None,
            originating_operator=run.context.get("originating_operator"),
            run_id=run.id,
            pinned=pinned,
            edition_offer=edition,
        )
        assert edition_outcome is not None
        if edition_outcome.contains_restricted:
            await merge_context(db, run, {"contains_restricted": True})
        return _tool_result(
            edition_outcome.output, is_error=edition_outcome.output.startswith("ERROR")
        )

    if core_call and name in CONTROL_TOOL_NAMES:
        # Every member of CONTROL_TOOL_NAMES is intercepted by name above --
        # REQUEST_DECISION/SEARCH_KNOWLEDGE/SEARCH_MEMORY/MEMORY_WRITE/
        # DELEGATE_TASK by the block just before this one, ASK_USER by its own
        # branch further up (it now has real MCP semantics: park + resume,
        # same as an approval) -- so nothing reaches this branch today. It
        # stays as a backstop: a control tool added to CONTROL_TOOL_SCHEMAS
        # later without its own _call_tool branch lands here with a readable
        # refusal instead of falling through to the generic tool-routing
        # pipeline below, which would misread it as an ordinary connection
        # tool.
        if (sim := _rehearse()) is not None:
            return _tool_result(sim.output)
        return _tool_result(
            f"ERROR: '{name}' is not available through the tool gateway", is_error=True
        )

    # A file named by its name is pinned to its id, and a reference that
    # resolves to no file this run may use (another run's id, a workspace
    # path) is refused, before the call is decided: the decision, a held
    # approval and the call that runs name one file, never "whatever carries
    # this name later".
    connection = conn.name if conn is not None else None
    remembered_paths = _remembered_file_paths(run.context, advertised, connection)
    if remembered_paths is None and conn is not None:
        # The record does not cover this tool's system (it was down when the
        # run listed its tools): listed again before anything is decided.
        await _list_tools(db, run=run, agent=agent, dept=dept, conns=conns)
        remembered_paths = _remembered_file_paths(run.context, advertised, connection)
    #: Not even listing the tools again told where this tool takes a file.
    #: A call that runs now has its files resolved, and their reach checked,
    #: as it is sent; one that would be held, or run on an approval, is
    #: refused below -- an approval must name a file id, never a name.
    unknown_files = remembered_paths is None and bool(conns)
    file_refusal: str | None = None
    file_paths = remembered_paths or []
    if file_paths:
        try:
            arguments = await pin_and_check_file_arguments(arguments, file_paths, RunFiles.of(run))
            await inherit_from_files(db, run, file_ids_of(arguments, file_paths))
        except FileReferenceError as exc:
            file_refusal = str(exc)
    tc = ToolCall(id=str(uuid.uuid4()), name=name, arguments=arguments)
    clock.mark("prepare")
    # The tool as the listing showed it: tiered by its annotations, its rule
    # conditions resolved against its schema -- as the other runtimes do.
    gate_spec = _gate_spec(run.context, advertised)
    call_tier = classify_tier(
        tc.name,
        scopes=scopes,
        config=cfg,
        annotations=gate_spec.get("annotations"),
        arguments=tc.arguments,
        core=is_core_call(tc.name, routed=routed),
    )
    attribute_specs = _manifest_guardrail_attributes(conn)

    def _read_annotations(read_tool: str) -> Mapping[str, Any] | None:
        """A read tool's annotations as the listing showed them (`_gate_spec`,
        under the name it was advertised as)."""
        shown = advertised_as(run.context, connection or "", read_tool)
        return _gate_spec(run.context, shown).get("annotations")

    # May the call's data reach whoever asked: checked before anything is read
    # for it, applied to the decision below. Judged on what would be sent.
    # A call approved with a decider's own words is judged as it was asked.
    decisions = await live_decisions(
        db, context=run.context, tenant_id=run.tenant_id, task_id=run.task_id
    )
    # The call on ITS system: the model names a connection's tool, and the
    # route above replaced that name with the tool's own, which another
    # system may offer too.
    this_call = call_target(
        run.context,
        connection_id=conn.id if conn is not None else None,
        core=is_core_call(tc.name, routed=routed),
        tool=tc.name,
        systems=[c.name for c in conns],
        core_names=CONTROL_TOOL_NAMES,
    ).call(_call_sig(tc))
    asked = runs_as_asked(decisions, this_call)
    with as_asked(run, asked):
        data_check = (
            await check_data(
                db, run=run, agent=agent, conn=conn, tool=tc.name, arguments=tc.arguments
            )
            if conn is not None and not is_core_call(tc.name, routed=routed)
            # Offered by a system the run can no longer find.
            else no_connection()
            if not is_core_call(tc.name, routed=routed) and (route is not None or lost)
            else DataCheck()
        )
    # The record the rules compare is read first, on the arguments decided
    # below.
    record_values = (
        await pool_record_values(
            db,
            run=run,
            agent=agent,
            conn=conn,
            guardrails=guardrails,
            tool=tc.name,
            arguments=tc.arguments,
            tier=call_tier,
            value_spec=value_spec,
            attribute_specs=attribute_specs,
            annotations_of=_read_annotations,
            data_check=data_check,
            asked=asked,
        )
        if conn is not None and file_refusal is None and not is_core_call(tc.name, routed=routed)
        else NO_RECORD_VALUES
    )
    decision = _authorize(
        agent,
        tc,
        frame=frame,
        guardrails=guardrails,
        tier=call_tier,
        input_schema=gate_spec.get("inputSchema"),
        skill_tool_names=skill_tool_names,
        delegation_depth=int(run.context.get("delegation_depth", 0)),
        skill_thresholds=tuple(
            g.gt
            for s in active
            for g in s.definition.guardrails
            if g.type == "value_threshold" and g.then == "require_approval"
        ),
        narrowing=narrowing,
        is_team_lead=bool(pinned["is_team_lead"]),
        connection_key=conn.name if conn is not None else None,
        tool_scopes=scopes,
        value_spec=value_spec,
        guardrail_attribute_specs=attribute_specs,
        recipient_fields=_declared_recipient_fields(conn.config if conn is not None else None),
        chat_mode=mode_from_context(run.context),
        edition_offer=edition,
        routed=routed,
        record_values=record_values,
        config=cfg,
    )
    if file_refusal is not None and decision.effect is not Effect.DENY:
        # Refused before it is held: an approval of a call that cannot run
        # would only ask a person for nothing.
        decision = Decision(Effect.DENY, file_refusal)
    elif unknown_files and decision.effect is Effect.REQUIRE_APPROVAL:
        decision = Decision(
            Effect.DENY, await _unknown_files_reason(db, run, conn, tc.name, advertised)
        )
    if conn is not None:
        decision = await apply_check(db, run=run, conn=conn, decision=decision, check=data_check)
        await store_notes(db, run)
    elif data_check.refusal is not None:
        decision = Decision(Effect.DENY, data_check.refusal, reason_code=DATA_RIGHTS)
    if (
        route is None
        and not lost
        and not is_core_call(tc.name, routed=routed)
        and decision.effect is Effect.REQUIRE_APPROVAL
        and not is_rehearsal(run)
    ):
        # No tool of this run: held, its card would name a system it does not go to, and the
        # yes to it could never be carried out.
        decision = Decision(Effect.DENY, f"unknown tool {tc.name!r}")
    # Honour an operator's earlier decision on this exact call (resume) -- an
    # approval only until the call it approved has run once.
    approved_call = False
    #: What the call would need were its approval gone by dispatch: claimed
    #: only then (see `_claim_or_ask` below), so a call refused before it
    #: runs never spends a person's "yes".
    held_decision = decision
    if decision.effect is Effect.REQUIRE_APPROVAL:
        verdict = decisions.get(this_call)
        if verdict == "approve" and decisions.available(this_call):
            approved_call = True
            decision = guardrail_runtime.approved(decision)
        elif verdict == "reject":
            decision = Decision(Effect.DENY, rejection_text(decisions.entry(this_call)))
    elif decision.effect is Effect.ALLOW and (
        asked or (conn is not None and decisions.available(this_call))
    ):
        # Not held any more, but somebody said yes to this very call: it runs on that
        # approval all the same, so that it does so once, and does so.
        approved_call = True
        held_decision = Decision(Effect.REQUIRE_APPROVAL, "the approval was used up")
    decision = told_why(decision, decisions, this_call)
    decision = await told_of_changed_system(
        db, run=run, decisions=decisions, call=this_call, decision=decision
    )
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
    if decision.effect is Effect.REQUIRE_APPROVAL and stands_for(cfg, tc.name) is not None:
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

    await append_event(
        db,
        tenant_id=run.tenant_id,
        actor_type="agent",
        actor_id=agent.id,
        category="tool_action",
        action=f"tool.call:{tc.name}",
        resource={
            "tool": tc.name,
            "arguments": told_arguments(
                tc.name,
                tc.arguments,
                core=is_core_call(tc.name, routed=routed),
                nobodys=decision.effect is Effect.DENY
                and route is None
                and not lost
                and is_nobodys(
                    name,
                    offered={each.tool for each in routes.values()},
                    withheld=run.context.get("tool_withheld") or {},
                    connections=[each.name for each in conns],
                ),
            ),
            **run_link(run.id, run.context),
        },
        decision=decision.effect.value,
        reason=decision.reason or None,
        originating_operator=run.context.get("originating_operator"),
    )

    async def _ask(decision: Decision) -> dict[str, Any]:
        """Park the run on a new approval for this call."""
        # Which record this call is about, resolved from the SAME pure helper
        # the blast-radius and claim machinery below already uses -- so the
        # link on the approval and the record the run is reaching for can
        # never disagree. A search names a kind of record rather than one and
        # gets None here, which resolves to no link.
        # Config only: the env is resolved further down, for a call that runs.
        held_ctx = link_context(conn)
        held_record = the_record(record_identities(tc.name, tc.arguments, focus_spec, cfg))
        # Why the call is held, for "Immer erlauben" and for learning from
        # the decision (`guardrails.card_rule`), as the other runtimes store it.
        held_by = card_guardrail(
            decision.context, connection=conn.name if conn is not None else None, tool=tc.name
        )
        ar = await raise_approval(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            task_id=run.task_id,
            action_type="tool_send",
            title=f"{agent.name} wants to call {tc.name}",
            detail=decision.reason,
            payload={
                "tool": tc.name,
                "arguments": tc.arguments,
                "run_id": str(run.id),
                # The call's tier and connection, as the engine stores them
                # (`engine._card_connection`): None for a core tool, which no
                # agent rule can name, whatever connection the run has.
                "risk_tier": card_tier(call_tier, tc.name, tc.arguments, scopes=scopes, config=cfg),
                **(
                    {"connection_id": None}
                    if is_core_call(tc.name, routed=routed)
                    else {"connection_id": str(conn.id)}
                    if conn is not None
                    else {}
                ),
                **({"guardrail": held_by} if held_by is not None else {}),
                # Every file the call names, where it goes, and -- rendered
                # once the card is committed -- a preview (`oc8.previews.card`).
                **(
                    await held_file_terms(
                        db, files=RunFiles.of(run), arguments=tc.arguments, paths=file_paths
                    )
                ),
            },
            reason_code=decision.reason_code,
            reason_context=decision.context,
            record_url=(
                link_for(held_ctx, entity=held_record[0], ref=held_record[1], args=tc.arguments)
                if held_record is not None
                else None
            ),
            related_links=related_links(held_ctx, tc.arguments),
        )
        # Park the run and return immediately -- no bounded wait. The adapter
        # polls for the park marker every couple of seconds (runtime.py's
        # _POLL_SECONDS) and tears the container down the moment it sees one, so
        # a wait here can never be outlived by an operator's decision; it only
        # holds this call open while the ground gets pulled out from under it.
        # When that happened the harness never got a tool_result for the call
        # in flight, its transcript ended in a dangling tool_use, and the model
        # endpoint rejected the resumed transcript outright (400). Returning the
        # readable "parked, do not retry" error right away is what lets the
        # harness record a proper tool_result and keeps the transcript
        # resumable. This reverses Decision 1 in docs/superpowers/specs/
        # 2026-07-25-tool-gateway-design.md -- see "Reversed 2026-07-27" there.
        await merge_context(
            db,
            run,
            {
                "isolated_result": {
                    "status": "waiting_for_approval",
                    "output": decision.reason or "",
                }
            },
        )
        await db.commit()
        await _rebind_tenant(db, run.tenant_id)
        await publish_created(db, ar)
        return _tool_result(
            f"This action needs human approval ({decision.reason or 'threshold reached'}). "
            "The run is parked; it continues once an operator decides. "
            "Do not retry and do not work around it.",
            is_error=True,
        )

    # Also without a connection: a policy may still ask for an approval, and
    # with no scopes the call tiers as a side effect and is simulated.
    if (
        decision.effect is not Effect.DENY
        and (
            sim := _rehearse(
                tier=lambda: call_tier,
                needs_approval=decision.effect is Effect.REQUIRE_APPROVAL,
            )
        )
        is not None
    ):
        return _tool_result(sim.output)

    if decision.effect is Effect.REQUIRE_APPROVAL:
        return await _ask(decision)

    if decision.effect is Effect.DENY:
        denied = tool_denied(decision, frame=frame, agent=agent, conn=conn, narrowing=narrowing)
        if denied is not None:
            await record_tool_denied(db, run, denied)
            return _tool_result(denied.model_message(), is_error=True)
        return _tool_result(f"ERROR: {decision.reason or 'denied'}", is_error=True)
    if conn is None:
        return _tool_result("ERROR: no tool server available", is_error=True)

    # Idempotency (§8.7 R5) for calls that CHANGE something. Reads are exempt:
    # replaying a search would hide the changes the agent is meant to observe.
    writes = required_right(tc.name, scopes) != "read"
    # Without a login nothing was judged: the call goes on to fail for want of
    # one, never to an earlier call's answer.
    may_answer = data_check.may_answer

    # Who may touch this record, and how far this run may reach.
    #
    # Both questions are about a CHANGE to one named record, so both are asked
    # here and only here. A search names a kind of record rather than one, and
    # two agents reading the same queue is not a conflict -- it is how a queue
    # works.
    identities = (
        changed_records(tc.name, tc.arguments, focus_spec, cfg, run_id=run.id)
        if writes and may_answer
        else ()
    )
    #: The claims this very call made, given back if it creates nothing.
    claimed: list[tuple[str, str]] = []

    async def _created_nothing() -> None:
        await give_back_created(db, tenant_id=run.tenant_id, run_id=run.id, taken=claimed)

    if identities:
        new = await new_records(db, tenant_id=run.tenant_id, run_id=run.id, identities=identities)
        if new:
            limit = records_per_run(frame)
            touched = await records_touched(db, tenant_id=run.tenant_id, run_id=run.id)
            if limit and touched < limit < touched + len(new):
                # Only this one call is too big: the run may go on with less.
                return _tool_result(blast_refusal(touched, limit, more=len(new)), is_error=True)
            if limit and touched >= limit:
                entity, ref = new[0]
                return await _stop_for_blast_radius(
                    db,
                    run=run,
                    agent=agent,
                    entity=entity,
                    ref=ref,
                    touched=touched,
                    limit=limit,
                )
        taken = await claim_records(
            db,
            tenant_id=run.tenant_id,
            identities=identities,
            run_id=run.id,
            agent_id=agent.id,
            taken=claimed,
        )
        if taken is not None:
            (entity, ref), holder = taken
            label = (
                describe_call(tc.name, tc.arguments, focus_spec, cfg)
                if len(identities) == 1
                else None
            ) or f"{entity} {ref}"
            # Recorded, or the only evidence that two agents coordinated at all
            # would be the ABSENCE of a duplicate -- which looks exactly like
            # nothing having happened.
            await record_activity(
                db,
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                status="info",
                message=f"Leaves {label} to {holder.agent_name}",
            )
            await db.commit()
            await _rebind_tenant(db, run.tenant_id)
            return _tool_result(claim_refusal(label, holder), is_error=True)

    target = outward_target(
        tc.name,
        tc.arguments,
        focus_spec,
        outward_tools,
        skip_spec=cfg.get("outward_skip_spec"),
    )
    reader = (
        await stored_reader(db, data_check, run=run, agent=agent, conn=conn, tool=tc.name)
        if may_answer and (writes or target is not None)
        else Reader()
    )
    #: The person's yes the call runs on.
    approval = next(iter(decisions.open_for(this_call)), None) if approved_call else None
    if writes and may_answer and run.task_id is not None:
        replay = await replayed_result(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            tool=tc.name,
            arguments=tc.arguments,
            reader=reader,
            connection_id=conn.id,
            approval=approval,
        )
        if replay is not None:
            # Enriched like the first result, so a resumed harness sees the
            # same links. The env is where a link's base URL may come from. A
            # LISTING resolve without a tool: no `connection.used` audit for a
            # call that never reached the connection, and no connect prompt on
            # the run from a cosmetic lookup.
            replay_ctx = link_context(conn)
            if replay_ctx is not None:
                try:
                    replay_env = (await _env(conn, db, run, listing=True)).env
                    replay_ctx = replace(replay_ctx, env=replay_env)
                except Exception:
                    logger.warning(
                        "record link env for %s could not be resolved", conn.name, exc_info=True
                    )
            overview = await overview_for(
                db,
                run=run,
                agent=agent,
                conn=conn,
                login=reader.account,
                tool=tc.name,
                arguments=tc.arguments,
                result=replay,
            )
            replay, issued = await enrich_and_remember(
                db,
                tenant_id=run.tenant_id,
                scope=await link_scope(db, run=run),
                ctx=replay_ctx,
                tool_name=tc.name,
                arguments=tc.arguments,
                output=replay,
            )
            replay, cite = await number_records(
                db,
                run=run,
                conn=conn,
                login=reader.account,
                check=data_check,
                tool=tc.name,
                arguments=tc.arguments,
                output=replay,
                issued=issued,
            )
            await _audit_result(
                db,
                run=run,
                agent=agent,
                conn=conn,
                tool=tc.name,
                ok=not replay.startswith("ERROR:"),
            )
            await db.commit()
            return _tool_result(with_overview(replay, cite, overview))

    # Before the call, never after: the point is that the recipient is not
    # reached a second time, and a check that ran afterwards would only be able
    # to report it.
    # A call a person approved through its card is the person's decision: the
    # guard stops unattended repeats, never a human's "yes" (E2E N1).
    if target is not None and may_answer and not approved_call:
        sent_before = await delivery_refusal(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            target=target,
            reader=reader,
            connection_id=conn.id,
        )
        if sent_before is not None:
            await _created_nothing()
            return _tool_result(sent_before, is_error=True)

    # Usage limits, last before the call: anything refused above never used up
    # the agent's budget. Settled below -- given back only for a call that
    # never reached the tool.
    usage_hold = await reserve_usage(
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
    if usage_hold.refusal is not None:
        await _created_nothing()
        await record_limit_refusal(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            tool=tc.name,
            arguments=tc.arguments,
            refusal=usage_hold.refusal,
            link=run_link(run.id, run.context),
            originating_operator=run.context.get("originating_operator"),
        )
        await db.commit()
        await _rebind_tenant(db, run.tenant_id)
        return _tool_result(usage_hold.refusal, is_error=True)

    focus = describe_call(tc.name, tc.arguments, focus_spec, cfg)
    names_record = names_a_record(tc.name, tc.arguments, focus_spec, cfg)
    clock.mark("guards")
    started = time.monotonic()
    try:
        # Resolved inside the guard: minting an OAuth-backed token is now part
        # of this, and a failure there belongs to the model as a tool error --
        # not as a 500 out of the whole tools/call. Done before the live-log
        # line so that line can carry the record's own address.
        launch = await _env(conn, db, run, tool=tc.name, asked=asked)
        env = launch.env
        clock.mark("access")
        if not data_check.covers(launch.identity.login):
            raise PermissionError(no_access_text(conn, data_check.asker))
    except ConnectionRequired as exc:
        # Already recorded on the run for the "connect" call to action; the
        # model gets the reason verbatim (it starts `connection_required:`).
        await _audit_result(
            db, run=run, agent=agent, conn=conn, tool=tc.name, ok=False, started=started
        )
        await usage_hold.settle(succeeded=False)
        await _created_nothing()
        if rehearsal:
            # Nothing recorded: a test run asks nobody to connect an account.
            return _tool_result(human_wait("account").output)
        return _tool_result(str(exc), is_error=True)
    except Exception as exc:  # surface to the model, not as a broken server
        await _audit_result(
            db, run=run, agent=agent, conn=conn, tool=tc.name, ok=False, started=started
        )
        await usage_hold.settle(succeeded=False)
        await _created_nothing()
        return _tool_result(f"ERROR: {exc}", is_error=True)
    # The approval is claimed here, just before dispatch -- after every check
    # that may still refuse the call (usage, the account, the guards above), so
    # a refused call keeps it -- and committed at once: of two identical
    # requests racing on one approval exactly one wins it; the other is asked
    # again. Kept when the call then fails -- the far system may have acted
    # first (`claim_approval`).
    if approved_call:
        approval = await claim_approval(db, run, decisions, this_call)
        if approval is None:
            await usage_hold.settle(succeeded=False)
            await _created_nothing()
            if rehearsal:
                # A rehearsal never asks a person: the lost approval is simulated.
                return _tool_result(human_wait("approval").output)
            return await _ask(held_decision)
        await db.commit()
        await _rebind_tenant(db, run.tenant_id)
    link_ctx = link_context(conn, env)
    record_url = (
        link_for(link_ctx, entity=ident[0], ref=ident[1], args=tc.arguments)
        if (ident := the_record(record_identities(tc.name, tc.arguments, focus_spec, cfg)))
        else None
    )
    if focus is not None:
        await note_focus(
            db,
            tenant_id=run.tenant_id,
            agent_id=agent.id,
            task_id=run.task_id,
            focus=focus,
            specific=names_record,
            record_url=record_url,
        )
    # The approval's claim and the focus note.
    clock.mark("guards")
    timing = CallTiming()
    try:
        # Reused across calls: the handshake behind this costs ~3s and the call
        # itself ~50ms, so paying it per call was the whole of the latency.
        # Same launch arguments as the tools/list path above (`pool_launch`).
        pool = pool_launch(conn, launch)
        with collect_kept_files() as kept:
            output = await mcp_pool.call(
                conn.id,
                tool=tc.name,
                arguments=tc.arguments,
                files=RunFiles.of(run),
                timing=timing,
                # Only a read is sent again when throttled; a write never is.
                read=mcp_pool.counts_as_read(
                    account_right=launch.right,
                    call_right=required_right(tc.name, scopes),
                    annotations=gate_spec.get("annotations"),
                    classified=classifies(tc.name, scopes),
                ),
                system=conn.name,
                **pool,
            )
    except Exception as exc:  # surface to the model, not as a broken server
        await _audit_result(
            db, run=run, agent=agent, conn=conn, tool=tc.name, ok=False, started=started
        )
        if rehearsal and isinstance(exc, ElicitationNeeded):
            # The tool asked a person mid-call; nobody answers during a test run.
            await usage_hold.settle(succeeded=False)
            return _tool_result(human_wait("user").output)
        # A call that reached the tool counts, even if it failed or timed out:
        # the far system may have acted first. Only a session that never
        # opened gives the count back.
        await usage_hold.settle(succeeded=not never_reached_the_tool(exc))
        if changed_nothing(exc):
            await _created_nothing()
        # A bulk call may have changed some of its records first.
        await touches.note_touch(
            db,
            run=run,
            conn=conn,
            login=login_key(conn, launch.identity.login),
            tool=tc.name,
            arguments=tc.arguments,
            result=f"ERROR: {exc}",
        )
        return _tool_result(f"ERROR: {exc}", is_error=True)
    clock.split_pool(timing)
    # Reached the tool: counts, even if the tool reported an error.
    await usage_hold.settle(succeeded=True)
    duration_ms = int((time.monotonic() - started) * 1000)
    answered_ok = not output.startswith("ERROR:")

    # Now that the call has answered, the record's own name is available -- it is
    # in the RESULT, never in the arguments -- so the card can say WHICH ticket
    # rather than only its number. Deliberately after the call and never in its
    # way: a failed lookup leaves the number, which is what the card had before.
    if focus is not None and names_record:
        title = record_title(output, focus_ref_id(tc.arguments, focus_spec), focus_spec)
        if title:
            await note_focus(
                db,
                tenant_id=run.tenant_id,
                agent_id=agent.id,
                task_id=run.task_id,
                focus=f"{focus} \u201e{title}\u201c",
                specific=True,
                feed=False,  # the feed already has this call; only the card gains
                record_url=record_url,
            )

    if target is not None and run.task_id is not None:
        await remember_delivery(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            target=target,
            account=login_key(conn, launch.identity.login),
            connection_id=conn.id,
        )
    if writes and run.task_id is not None:
        # Only a SUCCESSFUL side effect is worth replaying; recording a failure
        # would answer a legitimate retry with the old error forever.
        await record_invocation(
            db,
            tenant_id=run.tenant_id,
            task_id=run.task_id,
            tool=tc.name,
            arguments=tc.arguments,
            result=output,
            account=login_key(conn, launch.identity.login),
            connection_id=conn.id,
            approval=approval,
        )
    await touches.note_touch(
        db,
        run=run,
        conn=conn,
        login=login_key(conn, launch.identity.login),
        tool=tc.name,
        arguments=tc.arguments,
        result=output,
    )
    overview = await overview_for(
        db,
        run=run,
        agent=agent,
        conn=conn,
        login=login_key(conn, launch.identity.login),
        tool=tc.name,
        arguments=tc.arguments,
        result=output,
    )
    # After the replay record (it stays raw), before the fence (which wraps the
    # links too), and before the commit, so the issued links are kept with it.
    output, issued = await enrich_and_remember(
        db,
        tenant_id=run.tenant_id,
        scope=await link_scope(db, run=run),
        ctx=link_ctx,
        tool_name=tc.name,
        arguments=tc.arguments,
        output=output,
    )
    output, cite = await number_records(
        db,
        run=run,
        conn=conn,
        login=login_key(conn, launch.identity.login),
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
    await _audit_result(
        db, run=run, agent=agent, conn=conn, tool=tc.name, ok=answered_ok, duration_ms=duration_ms
    )
    await db.commit()
    clock.mark("after")
    record_tool_phases(clock.phases(), path="gateway")
    # Fenced, so what a stranger wrote cannot pass itself off as an instruction
    # from oc8. Only the connection's answer -- never this gateway's own
    # refusals, which are the one voice the model must not disregard.
    fenced = fence(shorten_long_strings(output), source=f"{conn.name}:{tc.name}")
    # oc8's own lines, after the fence: how the agent gets each fetched file
    # into its own workspace.
    told = "\n".join([fenced, *_fetch_lines(run.id, kept)])
    return _tool_result(with_overview(told, cite, overview))


def _fetch_lines(run_id: uuid.UUID, kept: list[KeptFile]) -> list[str]:
    """One line per file the call kept: where in the CLI's workspace it goes
    and the command that pulls it there -- never the bytes, never the token.

    The gateway cannot write into the CLI's sandbox (nothing may unpack into
    a sandbox once its command runs, see `SandboxDriver.put_archive`), so the
    agent pulls the file itself from the run's file endpoint
    (`internal_agent.get_run_file`) with its own run token. The same cap as
    an isolated run's placement (`run_tool_files_max_bytes`) applies; a
    larger file stays a run file only."""
    settings = get_settings()
    limit = settings.run_tool_files_max_bytes
    lines: list[str] = []
    for file in kept:
        size = len(file.raw)
        if size > limit:
            lines.append(
                f"[File kept as run file {file.file_id} ({file.mime_type}, {size} bytes); "
                f"too large to place in {INPUT_PATH} (at most {limit // (1024 * 1024)} MB). "
                "Pass its id where a tool takes a file.]"
            )
            continue
        path = f"{INPUT_PATH}{fetched_input_name(file.name, file.file_id)}"
        url = f"{settings.internal_base_url}/api/v1/internal/agent/{run_id}/files/{file.file_id}"
        lines.append(
            f"[File kept as run file {file.file_id} ({file.mime_type}, {size} bytes). "
            f"To place it at {path} in your workspace, run: {fetch_command(url=url, path=path)}]"
        )
    return lines


async def _stop_if_cancelled(db: DbSession, *, run: m.AgentRun) -> dict[str, Any] | None:
    """The per-step cancel probe (§7.2) for a gateway-driven run, or None.

    The same probe, in the same order, as the isolated `/step` (`run_stop`):
    an operator's cancel, the tenant activity gate, then an ownership change
    after an input was delivered. The call is refused as a tool error the
    model can read, and a kind the executor cannot read off run_cancellation
    is recorded on the run context exactly as `/step` records it. The run then
    ends the way every gateway run ends: the runtime's poll loop asks the
    executor's cancel probe, returns "interrupted", and the executor resolves
    the cancellation kind from that record."""
    stop = await run_stop(db, run)
    if stop is None:
        return None
    if stop.context_patch:
        await merge_context(db, run, stop.context_patch)
        await db.commit()
        await _rebind_tenant(db, run.tenant_id)
    logger.info("run %s: tool call refused, the run is stopping (%s)", run.id, stop.kind)
    return _tool_result(f"ERROR: {stop.reason} Do not call any more tools.", is_error=True)


async def _with_run_inputs(
    db: DbSession, *, run: m.AgentRun, payload: dict[str, Any]
) -> dict[str, Any]:
    """An external runtime has no step loop oc8 can reach into, so a message
    written to its run rides on the next tool result (spec §3.2).

    Stamped and committed before the result leaves: the tool call has already
    committed its own work above, and this request's transaction is short, so
    the consumer lock is held only for this. Delivered at most once -- a
    result lost on the wire after the commit takes its inputs with it, the
    same as the tool output it carries."""
    from oc8.runtime.run_inputs import (
        consume_run_inputs,
        format_input_message,
        has_pending_run_inputs,
        publish_inputs_consumed,
        step_hint,
    )

    # `_call_tool` may have committed, which drops the transaction-local GUC;
    # re-pinning it first is what lets the probe see the rows at all (RLS
    # fails closed). The probe is a plain read: the common tool result, with
    # nothing waiting, takes no consumer lock and locks no rows.
    await _rebind_tenant(db, run.tenant_id)
    if not await has_pending_run_inputs(db, run_id=run.id):
        return payload
    consumed = await consume_run_inputs(db, run_id=run.id, step=step_hint(run.context or {}))
    if not consumed:
        return payload
    for item in consumed:
        await record_text_author(db, run, item.author_member_id)
    await db.commit()
    await publish_inputs_consumed(run.tenant_id, run_id=run.id, consumed=consumed)
    extra = [
        {"type": "text", "text": format_input_message(c.author_name, c.text)} for c in consumed
    ]
    return {**payload, "content": [*payload.get("content", []), *extra]}


# --------------------------------------------------------------------- route


@router.post("")
@router.post("/")
async def mcp_endpoint(
    request: Request,
    db: DbSession,
    principal: CurrentPrincipal,
) -> Any:
    run, agent, dept, conns = await _caller(db, principal)
    try:
        body = await request.json()
    except Exception:
        return _error(None, _PARSE_ERROR, "invalid JSON")
    if not isinstance(body, dict):
        return _error(None, _INVALID_REQUEST, "expected a JSON-RPC object")

    method = str(body.get("method", ""))
    rpc_id = body.get("id")
    params = body.get("params") or {}

    # A notification carries no id and MUST NOT be answered with a result; a
    # harness treats an unexpected response as a protocol error.
    if rpc_id is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    if method == "initialize":
        told = await _initialize_result(db, run=run, agent=agent, dept=dept, conns=conns)
        return _result(rpc_id, without_marks(told))
    if method == "ping":
        return _result(rpc_id, {})
    if method == "tools/list":
        tools = await _list_tools(db, run=run, agent=agent, dept=dept, conns=conns)
        return _result(rpc_id, without_marks({"tools": tools}))
    if method == "tools/call":
        name = str(params.get("name", ""))
        if not name:
            return _error(rpc_id, _INVALID_REQUEST, "tools/call requires a name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(rpc_id, _INVALID_REQUEST, "arguments must be an object")
        # A runtime driven only through this gateway has no /step oc8 can
        # answer with "stop", so its next tool call is where it is stopped:
        # before the call runs and before any input rides along, so a stopping
        # run neither acts nor takes words it will never act on.
        stopped = await _stop_if_cancelled(db, run=run)
        if stopped is not None:
            return _result(rpc_id, stopped)
        try:
            payload = await _call_tool(
                db,
                run=run,
                agent=agent,
                dept=dept,
                conns=conns,
                name=name,
                arguments=arguments,
            )
        except HTTPException:
            raise
        except Exception as exc:
            return _error(rpc_id, _INTERNAL_ERROR, str(exc))
        payload = await _with_run_inputs(db, run=run, payload=payload)
        return _result(rpc_id, payload)

    return _error(rpc_id, _METHOD_NOT_FOUND, f"unknown method: {method}")
