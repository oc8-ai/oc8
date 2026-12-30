"""Department frames: the checks a frame's tools pass before they are stored, and
the cascade of a changed frame into the agents that live under it.

Shared by `api/v1/departments.py` (`PUT/reset /departments/{id}/tools`), the
personal departments' default frame (`api/v1/personal_departments.py`) and the
re-sync in `departments/personal.py`, so none of them imports a route module.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.publish_hooks import PublishHookFailed
from oc8.agents.versioning import (
    AwaitingHireApproval,
    NoChangesToPublish,
    draft_status,
    publish_version,
)
from oc8.authz.pdp import RIGHTS, ToolPolicy, narrowing_within_frame
from oc8.capas.discovery import connection_supports_value_spec, resolve_tool_pack_connection
from oc8.connections.limit_tools import unknown_limit_tools
from oc8.connections.pins import ConnectionNotAvailable, check_connections
from oc8.connections.tool_connection import not_retired
from oc8.guardrails.assignment import assignment_entry

logger = logging.getLogger(__name__)


class FrameChangeRefused(Exception):
    """A department frame change refused. `detail` is the body the routes
    answer with, as a 422."""

    def __init__(self, detail: dict[str, Any]) -> None:
        super().__init__(detail.get("error", "frame_change_refused"))
        self.detail = detail


class FrameToolsInvalid(FrameChangeRefused):
    """The tools fail a check before they are stored (`validate_frame_tools`)."""


class CascadePublishRefused(FrameChangeRefused):
    """A publish hook refused an agent the cascade publishes: the whole
    department change is refused, and the caller's transaction rolls back."""


#: The rights words the shipped department templates wrote before the frame
#: had `modify` (`write = true`, `send = true`). `ToolPolicy.from_json` and the
#: legacy conversion read neither: in a stored frame they grant nothing.
LEGACY_RIGHTS: tuple[str, ...] = ("write", "send")


def typed_tool_entry(raw: Any, *, grant_legacy: bool) -> Any:
    """A frame tool entry without the legacy rights words, which the write
    side refuses (`ToolPolicyWriteDTO` forbids unknown keys). With
    `grant_legacy` (a template being instantiated, whose author meant "may
    change") either word set grants `modify` where the entry does not say
    `modify` itself -- an explicit `modify` stays, as migration 0166 reads
    them; without it (a frame already stored, which the runtime reads with
    `modify` off) they are dropped and nothing is loosened. Anything that is
    no object is returned unchanged."""
    if not isinstance(raw, dict) or not any(k in raw for k in LEGACY_RIGHTS):
        return raw
    entry = {k: v for k, v in raw.items() if k not in LEGACY_RIGHTS}
    if "modify" not in entry:
        entry["modify"] = grant_legacy and any(raw.get(k) is True for k in LEGACY_RIGHTS)
    return entry


def typed_frame(frame: dict[str, Any], *, grant_legacy: bool) -> dict[str, Any]:
    """`frame` with every tool entry typed (`typed_tool_entry`)."""
    tools = frame.get("tools")
    if not isinstance(tools, dict):
        return dict(frame)
    return {
        **frame,
        "tools": {k: typed_tool_entry(v, grant_legacy=grant_legacy) for k, v in tools.items()},
    }


def clip_narrowing_to_frame(
    frame_tools: dict[str, Any], narrowing: dict[str, Any] | None
) -> dict[str, Any] | None:
    """The narrowing with every tool the frame no longer allows dropped (a key
    absent from `frame_tools`, a widening of it, or a malformed policy -- the
    keys `enforce_personal_narrowing` refuses), or `None` when nothing changes.
    A dropped key falls back to what the frame grants."""
    raw_tools = (narrowing or {}).get("tools")
    if not isinstance(raw_tools, dict):
        return None
    frame = {"tools": frame_tools}
    kept: dict[str, Any] = {}
    for key, raw in raw_tools.items():
        if key not in frame_tools:
            continue
        try:
            if narrowing_within_frame(frame, {"tools": {key: raw}}):
                continue
        except ValueError:
            continue
        kept[key] = raw
    if len(kept) == len(raw_tools):
        return None
    return {**(narrowing or {}), "tools": kept}


def fit_narrowing_to_frame(frame: dict[str, Any], narrowing: dict[str, Any]) -> dict[str, Any]:
    """A template's narrowing fitted into a personal department's frame by
    tightening it. Each tool keeps its `only`, `approval_actions`, `conditions`
    and limits; an `enabled`, a right or an approval threshold the frame does
    not grant comes down to the frame's, and a limit above the frame's to its
    maximum. A tool the closed frame does not list is dropped: it would grant
    nothing there. A malformed policy, or one that still does not fit, fails
    closed: the tool is switched off for the agent rather than left to the
    frame, which would lose the template's own approvals. Only ever tightens,
    so the agent gets no more than the frame allows, and an organisation's
    frame that is stricter than a template no longer refuses the hire."""
    raw_tools = narrowing.get("tools")
    if not isinstance(raw_tools, dict):
        return narrowing
    frame_tools = frame.get("tools") or {}
    kept: dict[str, Any] = {}
    for key, raw in raw_tools.items():
        if key not in frame_tools:
            continue
        if not isinstance(raw, dict):
            kept[key] = {"enabled": False}
            continue
        try:
            n = ToolPolicy.from_json(raw, strict=True)
        except (ValueError, KeyError, TypeError):
            kept[key] = {"enabled": False}
            continue
        f = ToolPolicy.from_json(frame_tools.get(key))
        policy = dict(raw)
        if n.enabled and not f.enabled:
            policy["enabled"] = False
        for right in RIGHTS:
            if getattr(n, right) and not getattr(f, right):
                policy[right] = False
        if f.approval_eur is not None and (
            n.approval_eur is None or n.approval_eur > f.approval_eur
        ):
            policy["approval_eur"] = f.approval_eur
        if n.limits:
            ceilings = {(lim.key, lim.per): lim.max for lim in f.limits}
            policy["limits"] = [
                {**lim.to_json(), "max": min(lim.max, ceilings.get((lim.key, lim.per), lim.max))}
                for lim in n.limits
            ]
        try:
            fits = not narrowing_within_frame({"tools": frame_tools}, {"tools": {key: policy}})
        except ValueError:
            fits = False
        kept[key] = policy if fits else {"enabled": False}
    return {**narrowing, "tools": kept}


def deviation_counts(tools: dict[str, Any], agents: Sequence[m.Agent]) -> dict[str, int]:
    counts: dict[str, int] = {key: 0 for key in tools}
    for agent in agents:
        for key in agent.narrowing_overridden_keys or []:
            if key in counts:
                counts[key] += 1
    return counts


async def cascade_department_tools_change(
    db: AsyncSession,
    *,
    old_tools: dict[str, Any],
    new_tools: dict[str, Any],
    agents: Sequence[m.Agent],
    clip_to_frame: bool = False,
) -> None:
    """Shared by `set_department_tools` and `reset_department_tool`: cascade
    each tool's new `enabled` default to every CURRENT agent in this
    department that has never *deliberately* touched this tool key, as an
    assignment entry (`guardrails.assignment`): on or off and the login,
    never a guardrail field -- those live in each agent's rules. See
    `set_department_tools`'s own long comment (unchanged, kept there rather
    than duplicated here) for why this reads `narrowing_overridden_keys` and
    never writes to it, and why the whole policy dict is written rather than
    a sparse `{"enabled": ...}` patch.

    Over the UNION of old/new keys rather than just `new_tools`, so a reset
    that removes a key from the frame entirely (no CAPA default to restore
    it to) still cascades that removal to agents who never overrode it --
    `new_tools.get(key, {})` there is an empty `ToolPolicy`, i.e. "disabled,
    no rights", the correct meaning of "this tool no longer exists here".

    Every touched agent is then PUBLISHED, because runs execute an agent's
    published version and not its row: without it, re-enabling a tool at the
    department would never reach a single agent (the frame alone cannot widen
    a pinned narrowing that says "disabled"). Only an agent with no pending
    draft is published, so the new version holds the cascade and nothing else;
    for one mid-edit, publishing would push that operator's unfinished draft
    live, so the cascade joins the draft instead and shows in its publish bar.
    `clip_to_frame` is for a personal department, whose frame is a ceiling no
    agent may exceed (`departments.personal.enforce_personal_narrowing`): beyond
    the cascade, every agent's narrowing then loses the tools `new_tools` no
    longer allows -- an overridden key too, which the cascade leaves alone -- and
    those agents are published like any other touched one.

    A publish hook refusing rejects the whole department change
    (`CascadePublishRefused`, which the routes answer as a 422, and `get_db`
    rolls every write back) rather than leave agents half-published.
    """
    changed_keys = {
        key
        for key in set(old_tools) | set(new_tools)
        if bool(new_tools.get(key, {}).get("enabled", False))
        != bool(old_tools.get(key, {}).get("enabled", False))
    }
    touched = [
        agent
        for agent in agents
        if any(key not in (agent.narrowing_overridden_keys or []) for key in changed_keys)
    ]
    clipped_ids: set[uuid.UUID] = set()
    if clip_to_frame:
        clipped_ids = {
            agent.id
            for agent in agents
            if clip_narrowing_to_frame(new_tools, agent.narrowing) is not None
        }
        touched = touched + [
            agent for agent in agents if agent.id in clipped_ids and agent not in touched
        ]
    # Read BEFORE the write below, which would make every one of them dirty.
    publishable = {agent.id for agent in touched if not (await draft_status(db, agent)).dirty}
    for key in changed_keys:
        new_policy = new_tools.get(key, {})
        for agent in agents:
            if key in (agent.narrowing_overridden_keys or []):
                continue  # a genuine, deliberate operator override -- never touch it
            narrowing = dict(agent.narrowing or {})
            agent_tools = dict(narrowing.get("tools", {}))
            previous = agent_tools.get(key)
            # Assignment only: on or off as the department now has it. What
            # the agent may do there is its rules (a closed frame's rights
            # are the floor, so the entry takes them).
            agent_tools[key] = assignment_entry(
                new_policy, frame_policy=new_policy if clip_to_frame else None
            )
            # The agent's login stays its own: a department change is about
            # what may be done, never whose account does it.
            if isinstance(previous, dict) and previous.get("connection_id"):
                agent_tools[key]["connection_id"] = previous["connection_id"]
            narrowing["tools"] = agent_tools
            agent.narrowing = narrowing
    if clip_to_frame:
        for agent in touched:
            clipped = clip_narrowing_to_frame(new_tools, agent.narrowing)
            if clipped is not None:
                agent.narrowing = clipped
                agent.narrowing_overridden_keys = sorted(
                    set(agent.narrowing_overridden_keys or []) & set(clipped.get("tools", {}))
                )
    await db.flush()
    for agent in touched:
        if agent.id not in publishable:
            logger.info(
                "department tool cascade deferred to existing draft: agent=%s",
                agent.id,
            )
            continue
        try:
            await publish_version(db, agent, note="department tool access changed", origin="system")
        except AwaitingHireApproval:
            # An agent still awaiting its hire approval is not live: the
            # approver approves the hire's v1, and the change waits in the
            # working copy instead of failing the department's cascade.
            continue
        except NoChangesToPublish:
            # The cascade wrote what the version already had.
            continue
        except PublishHookFailed as exc:
            raise CascadePublishRefused(
                {
                    "error": "publish_hook_rejected",
                    "agentId": str(agent.id),
                    "hook": exc.hook_name,
                    "reason": str(exc.cause),
                }
            ) from exc


async def refuse_unavailable_defaults(
    db: AsyncSession,
    tools: Mapping[str, Any],
    *,
    stored: Sequence[Any],
    department_id: uuid.UUID | None,
    may_manage: bool,
) -> None:
    """Raise `FrameToolsInvalid` (`connection_not_available`) for a default
    connection `tools` newly names that may not be the department's
    (`connections.pins`). `stored`: the tools as they are now.
    `department_id` None: the default frame of every personal department."""
    try:
        await check_connections(
            db, tools, stored=stored, department_id=department_id, may_manage=may_manage
        )
    except ConnectionNotAvailable as exc:
        raise FrameToolsInvalid(exc.detail) from exc


async def validate_frame_tools(
    db: AsyncSession, *, tenant_id: uuid.UUID, tools: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """The checks a department frame's tools must pass before they are stored,
    shared by `PUT /departments/{id}/tools` and the personal departments'
    default frame. `tools` is the frame's tool policies as plain dicts (a
    request's `model_dump()`). Returns them as the frame stores them; raises
    `FrameToolsInvalid` (`limit_names_unknown_tools`,
    `value_spec_not_supported`) otherwise."""
    new_tools = {key: dict(policy) for key, policy in tools.items()}

    unknown = await unknown_limit_tools(db, tenant_id=tenant_id, tools=new_tools)
    if unknown:
        raise FrameToolsInvalid({"error": "limit_names_unknown_tools", "violations": unknown})

    value_spec_violations: list[dict[str, str]] = []
    for key, policy in new_tools.items():
        # `only` is a plain tool-name allowlist -- meaningful for ANY
        # connection that has tools to restrict, with no dependency on a
        # `value_spec` (github_mcp/jira_mcp/microsoft365/google_workspace all
        # ship real `only`-based guardrail presets and declare no value_spec
        # at all; the frontend's own drawer already gates `only`'s visibility
        # on the connection having tool names, not on `hasValueSpec` --
        # `tool-guardrail-editor-drawer.tsx`). Only `approval_eur` (a
        # monetary threshold) genuinely needs to know a value_spec exists,
        # since that's where the threshold gets compared against.
        #
        # `only` is a list, not a nullable scalar like `approval_eur` -- the
        # frontend's GuardrailValue always sends `only: []` for a tool that
        # never had an allowlist, never `null`, so an `is not None` check
        # (matching approval_eur's real absent/present distinction) treats
        # every save as "wants an allowlist". Only a genuinely non-empty list
        # means the operator actually wants one.
        wants_eur = policy.get("approval_eur") is not None
        if not wants_eur:
            continue
        # `credential_id.is_(None)` picks the manifest row, never another
        # login sharing this same tenant-global name -- `POST /mcp/logins`
        # creates a SECOND `McpConnection` row with the same `name` (see its
        # own docstring), and a bare `.where(name == ...)` here would raise
        # `MultipleResultsFound` for any tenant that has pinned a login on
        # exactly the connections that have a value_spec.
        mcp_conn = (
            await db.execute(
                select(m.McpConnection)
                .where(
                    m.McpConnection.tenant_id == tenant_id,
                    m.McpConnection.name == key,
                    m.McpConnection.credential_id.is_(None),
                    not_retired(),
                )
                .order_by(m.McpConnection.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
        _cfg = mcp_conn.config if mcp_conn is not None and isinstance(mcp_conn.config, dict) else {}
        manifest_conn = resolve_tool_pack_connection(
            str(_cfg.get("_plugin_name", "")), str(_cfg.get("_connection_key", ""))
        )
        if not connection_supports_value_spec(manifest_conn):
            value_spec_violations.append({"connection": key, "field": "approval_eur"})
    if value_spec_violations:
        raise FrameToolsInvalid(
            {"error": "value_spec_not_supported", "violations": value_spec_violations}
        )

    return new_tools
