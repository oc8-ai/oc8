"""An agent's rules ("Was darf er?"): read and save them, the action
catalog and check the hire wizard uses before there is an agent, and free
text read as a rule (`POST /guardrails/interpret`: the instant parser, else
the interpreter; a draft the person still accepts).

Whoever may edit the agent may edit its rules (`api.deps.
authorize_agent_write`, called first). A save writes the working copy; the
rules take effect with "publish this version", as every other behavioural
field (`agents.versioning.publish_version`, which audits each rule that
then takes effect as `agent.guardrail_rule.took_effect`). Every save is
audited as `agent.guardrails.updated`.

A save never waits for a check: statuses are settled in the background
(`guardrails.status.schedule_refresh`, after the save commits), and the
browser polls `GET`, which schedules the refresh again when a pending
status went stale (`status.needs_refresh`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError

from oc8 import models as m
from oc8.agents.repo import visible_agent
from oc8.agents.versioning import version_payload
from oc8.api.deps import (
    DbSession,
    agent_write_allowed,
    authorize_agent_write,
    require_agent_write,
    require_departmental,
)
from oc8.api.v1.agents_write import refuse_rule
from oc8.audit import append_event
from oc8.authz import pdp
from oc8.authz.authority import authority_for_principal, tenant_wide_read
from oc8.authz.permissions import AGENT, DEPARTMENT, MANAGE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.copilot.guardrail_interpret import GuardrailNotUnderstood, interpret_rule_text
from oc8.departments.repo import personal_content_hidden
from oc8.guardrails.catalog import (
    ActionEntry,
    AdminRow,
    ConnectionActions,
    FieldOption,
    action_catalog,
    admin_rows,
    admin_rule_ids,
    internal_domains,
)
from oc8.guardrails.evaluate import in_effect, kinds_of, rule_applies, static_state, stricter
from oc8.guardrails.instant import parse_instant
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.model import (
    STATE_RANK,
    GuardrailRule,
    GuardrailSet,
    RuleScope,
    RuleStatus,
    State,
    parse_guardrails,
    rule_hash,
    rule_misfits,
)
from oc8.guardrails.runtime import assigned_policies
from oc8.guardrails.status import (
    check_rule,
    needs_refresh,
    schedule_refresh,
    stored_statuses,
    upsert_statuses,
)
from oc8.guardrails.validate import RuleRefused, needs_reconfirm, parse_for_save, validate_for_agent
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.schemas.dto import (
    ActionDTO,
    AdminRowDTO,
    AgentGuardrailsDTO,
    ConnectionActionsDTO,
    FieldOptionDTO,
    GuardrailCatalogDTO,
    GuardrailDraftDTO,
    RuleDTO,
    RuleStatusDTO,
    RuleStatusInfoDTO,
)
from oc8.schemas.requests import (
    GuardrailCatalogRequest,
    GuardrailCheckRequest,
    GuardrailInterpretRequest,
    GuardrailSetRequest,
)

router = APIRouter()

#: How a verdict's source shows in the action table.
_STATE_SOURCE: dict[str, str] = {
    "basic": "basic",
    "row": "row",
    "rule": "rule",
    "condition": "rule",
    "doubt": "rule",
    "strict": "strict",
    "broken": "strict",
    "risk_floor": "strict",
}


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")


# -- DTOs -------------------------------------------------------------------------


def _field_dto(option: FieldOption) -> FieldOptionDTO:
    return FieldOptionDTO(
        ref=option.ref.model_dump(),
        label=option.label,
        type=option.type,
        ops=list(option.ops),
        enum_values=list(option.enum_values),
    )


def _admin_floor(
    admin_frame: Mapping[str, Any] | None, connection: str, entry: ActionEntry
) -> State | None:
    """What the closed admin frame says about the action without its
    arguments: `never` where it withholds it, `approval` where it always
    asks, None otherwise."""
    if admin_frame is None:
        return None
    policies = pdp.effective_tool_policies(dict(admin_frame), {})
    if pdp.frame_denial(policies, connection_key=connection, right=entry.right, tool=entry.tool):
        return "never"
    policy = policies[connection]
    if (
        entry.right in policy.approval_actions
        or entry.tool in policy.approval_actions
        or policy.approval_eur == 0
    ):
        return "approval"
    return None


def _action_dto(
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    admin_frame: Mapping[str, Any] | None,
    connection: str,
    entry: ActionEntry,
) -> ActionDTO:
    verdict = static_state(
        gs, statuses, connection=connection, tool=entry.tool, tier=entry.tier, right=entry.right
    )
    state: State = verdict.state
    source = _STATE_SOURCE.get(verdict.source, "rule")
    admin = _admin_floor(admin_frame, connection, entry)
    if admin is not None and STATE_RANK[admin] >= STATE_RANK[state]:
        state, source = stricter(state, admin), "admin"
    kinds = kinds_of(entry.tier, entry.right)
    count = sum(
        1 for r in gs.rules if rule_applies(r, connection=connection, tool=entry.tool, kinds=kinds)
    )
    return ActionDTO(
        tool=entry.tool,
        label=entry.label,
        kind=entry.kind,
        tier=entry.tier,
        right=entry.right,
        state=state,
        state_source=source,
        rule_count=count,
        locked=admin == "never",
        fields=[_field_dto(f) for f in entry.fields],
    )


def _connection_dto(
    catalog: ConnectionActions,
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    admin_frame: Mapping[str, Any] | None,
) -> ConnectionActionsDTO:
    return ConnectionActionsDTO(
        connection=catalog.connection,
        label=catalog.label,
        actions=[
            _action_dto(gs, statuses, admin_frame, catalog.connection, a) for a in catalog.actions
        ],
        connection_fields=[_field_dto(f) for f in catalog.connection_fields],
        schema_known=catalog.schema_known,
    )


def _admin_row_dto(row: AdminRow) -> AdminRowDTO:
    return AdminRowDTO(
        connection=row.connection, tool=row.tool, kind=row.kind, state=row.state, note=row.note
    )


def _rule_dto(
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus | None,
    *,
    published: set[tuple[str, str]],
    locked: bool,
) -> RuleDTO:
    digest = rule_hash(rule)
    status_ = (
        RuleStatus(rule_hash=row.rule_hash, check=row.check, detail=dict(row.detail or {}))  # type: ignore[arg-type]
        if row is not None
        else None
    )
    info = RuleStatusInfoDTO(
        check=row.check if row is not None else "pending",
        detail=dict(row.detail or {}) if row is not None else {},
        interpretation=row.interpretation if row is not None else None,
        in_effect=in_effect(rule, status_) and (rule.id, digest) in published,
        needs_reconfirm=needs_reconfirm(rule),
    )
    return RuleDTO.model_validate(
        {**rule.model_dump(mode="json"), "status": info.model_dump(), "locked": locked}
    )


def _admin_frame(dept: m.Department | None) -> Mapping[str, Any] | None:
    """A personal agent's closed department frame; none for anybody else."""
    if dept is None or dept.kind != DEPARTMENT_KIND_PERSONAL:
        return None
    frame = dict(dept.frame or {})
    return frame if pdp.frame_is_closed(frame) else None


async def _published(db: DbSession, agent: m.Agent) -> set[tuple[str, str]]:
    """(rule id, hash) of every rule of the published version."""
    if agent.current_version_id is None:
        return set()
    version = await db.get(m.AgentVersion, agent.current_version_id)
    if version is None:
        return set()
    stored = version_payload(version).get("guardrails")
    if not stored:
        return set()
    return {(r.id, rule_hash(r)) for r in parse_guardrails(stored, strict=False).rules}


async def guardrails_dto(db: DbSession, agent: m.Agent, *, may_edit: bool) -> AgentGuardrailsDTO:
    """The agent's working-copy rules with their statuses, its actions and
    the admin's rows."""
    dept = await db.get(m.Department, agent.department_id)
    frame = dict(dept.frame or {}) if dept is not None else {}
    gs = parse_guardrails(agent.guardrails or None, strict=False)
    rows = await stored_statuses(db, agent_id=agent.id)
    current = {r.id: rows.get((r.id, rule_hash(r))) for r in gs.rules}
    statuses = {
        rule_id: RuleStatus(rule_hash=row.rule_hash, check=row.check, detail=dict(row.detail or {}))  # type: ignore[arg-type]
        for rule_id, row in current.items()
        if row is not None
    }
    admin_frame = _admin_frame(dept)
    locked = admin_rule_ids(gs, admin_frame)
    published = await _published(db, agent)
    narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
    connections = sorted(k for k, p in assigned_policies(frame, narrowing).items() if p.enabled)
    catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)
    return AgentGuardrailsDTO(
        basic=gs.basic,
        rules=[
            _rule_dto(r, current.get(r.id), published=published, locked=r.id in locked)
            for r in gs.rules
        ],
        actions=[_connection_dto(c, gs, statuses, admin_frame) for c in catalog],
        admin_rows=[_admin_row_dto(row) for row in admin_rows(admin_frame)],
        may_edit=may_edit,
        internal_domains=await internal_domains(db, tenant_id=agent.tenant_id),
    )


# -- routes -----------------------------------------------------------------------


@router.get("/agents/{agent_id}/guardrails", response_model=AgentGuardrailsDTO)
async def get_agent_guardrails(
    agent_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[HumanActor, Depends(require_departmental(perm(AGENT, VIEW)))],
) -> AgentGuardrailsDTO:
    authority = await authority_for_principal(request, db, actor.principal)
    agent = await visible_agent(
        db,
        scope=actor.scope,
        tenant_wide=tenant_wide_read(authority, perm(AGENT, VIEW)),
        agent_id=agent_id,
        member_id=actor.member.id,
        manage_all=tenant_wide_read(authority, perm(DEPARTMENT, MANAGE)),
    )
    if agent is None:
        raise _not_found()
    dept = await db.get(m.Department, agent.department_id)
    kind = dept.kind if dept is not None else ""
    # A personal agent's rules are its owner's, like its instructions.
    if personal_content_hidden(kind=kind, department_id=agent.department_id, scope=actor.scope):
        raise _not_found()
    may_edit = agent_write_allowed(
        kind=kind, department_id=agent.department_id, scope=actor.scope, authority=authority
    )
    if await needs_refresh(db, agent):
        schedule_refresh(agent.tenant_id, agent.id)
    return await guardrails_dto(db, agent, may_edit=may_edit)


def _rule_changes(before: GuardrailSet, after: GuardrailSet) -> dict[str, list[str]]:
    old = {r.id: r.model_dump(mode="json") for r in before.rules}
    new = {r.id: r.model_dump(mode="json") for r in after.rules}
    return {
        "added": sorted(set(new) - set(old)),
        "removed": sorted(set(old) - set(new)),
        "changed": sorted(k for k in set(old) & set(new) if old[k] != new[k]),
    }


@router.put("/agents/{agent_id}/guardrails", response_model=AgentGuardrailsDTO)
async def put_agent_guardrails(
    agent_id: uuid.UUID,
    body: GuardrailSetRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> AgentGuardrailsDTO:
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.deleted_at is not None or agent.is_tenant_assistant:
        raise _not_found()
    await authorize_agent_write(request, db, actor, agent.department_id, not_found=_not_found())
    before = parse_guardrails(agent.guardrails or None, strict=False)
    try:
        gs = parse_for_save(body.to_storage(), stored=before)
        await validate_for_agent(db, agent, gs)
    except RuleRefused as exc:
        raise refuse_rule(exc) from exc
    agent.guardrails = guardrails_json(gs)
    connections = sorted({r.scope.connection for r in gs.rules if r.scope.connection})
    catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)
    await upsert_statuses(db, agent=agent, gs=gs, catalog=catalog)
    principal = actor.principal
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=actor.member.id,
        category="authz",
        action="agent.guardrails.updated",
        resource={
            "agent_id": str(agent.id),
            "basic": {"before": before.basic, "after": gs.basic},
            **_rule_changes(before, gs),
            "by": principal.subject,
        },
        principal=principal,
    )
    schedule_refresh(agent.tenant_id, agent.id, db=db)
    return await guardrails_dto(db, agent, may_edit=True)


async def _writable_connections(
    db: DbSession, request: Request, actor: HumanActor, body: GuardrailCatalogRequest
) -> list[str]:
    """The requested connections the caller may see for the agent or the
    department the request names, after `authorize_agent_write` for its
    department (a refusal reads like a missing resource): an agent's
    assigned ones; under a closed (personal) frame only those it lists;
    otherwise every one (an agent may hold a connection its shared
    department does not list). 422 when neither is named."""
    if (body.agent_id is None) == (body.department_id is None):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "agent_or_department_required"}
        )
    allowed: set[str] | None = None
    if body.agent_id is not None:
        agent = await db.get(m.Agent, body.agent_id)
        if (
            agent is None
            or agent.deleted_at is not None
            or agent.is_tenant_assistant
            or agent.tenant_id != actor.principal.tenant_id
        ):
            raise _not_found()
        await authorize_agent_write(request, db, actor, agent.department_id, not_found=_not_found())
        dept = await db.get(m.Department, agent.department_id)
        frame = dict(dept.frame or {}) if dept is not None else {}
        narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
        allowed = {k for k, p in assigned_policies(frame, narrowing).items() if p.enabled}
    else:
        assert body.department_id is not None
        missing = HTTPException(status.HTTP_404_NOT_FOUND, "department not found")
        dept = await db.get(m.Department, body.department_id)
        if (
            dept is None
            or dept.deleted_at is not None
            or dept.tenant_id != actor.principal.tenant_id
        ):
            raise missing
        await authorize_agent_write(request, db, actor, dept.id, not_found=missing)
        frame = dict(dept.frame or {})
        if pdp.frame_is_closed(frame):
            tools = frame.get("tools")
            allowed = set(tools) if isinstance(tools, dict) else set()
    return [c for c in body.connections if allowed is None or c in allowed]


@router.post("/guardrails/catalog", response_model=GuardrailCatalogDTO)
async def guardrail_catalog(
    body: GuardrailCatalogRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> GuardrailCatalogDTO:
    """The actions of the named connections, for an agent's rules: the
    hire wizard has no agent yet, so each action shows its state under the
    default set. Scoped like every agent write (`_writable_connections`)."""
    tenant_id = actor.principal.tenant_id
    connections = await _writable_connections(db, request, actor, body)
    catalog = await action_catalog(db, tenant_id=tenant_id, connections=connections)
    default = GuardrailSet()
    return GuardrailCatalogDTO(
        actions=[_connection_dto(c, default, {}, None) for c in catalog],
        internal_domains=await internal_domains(db, tenant_id=tenant_id),
    )


def _checked(index: int, raw: Any, catalog: Sequence[ConnectionActions]) -> RuleStatusDTO:
    rule_id = raw.get("id") if isinstance(raw, Mapping) else None
    try:
        rule = GuardrailRule.model_validate(raw)
    except ValidationError as exc:
        return RuleStatusDTO(
            id=str(rule_id or index),
            check="uncheckable",
            detail={"error": "invalid_rule", "reason": str(exc)},
        )
    problems = rule_misfits(rule)
    if problems:
        return RuleStatusDTO(
            id=rule.id,
            check="uncheckable",
            detail={"error": "invalid_rule", "reason": "; ".join(problems)},
        )
    found = check_rule(rule, catalog)
    return RuleStatusDTO(id=rule.id, check=found.check, detail=dict(found.detail))


@router.post("/guardrails/check", response_model=list[RuleStatusDTO])
async def guardrail_check(
    body: GuardrailCheckRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> list[RuleStatusDTO]:
    """Each rule's check status against the named connections; stateless,
    for the hire wizard. An invalid rule is `uncheckable`. Scoped like the
    catalog (`_writable_connections`)."""
    connections = await _writable_connections(db, request, actor, body)
    catalog = await action_catalog(db, tenant_id=actor.principal.tenant_id, connections=connections)
    raws = [r.model_dump(by_alias=False, exclude_unset=True) for r in body.rules]
    return [_checked(i, raw, catalog) for i, raw in enumerate(raws)]


def _scope_hint(raw: Any) -> RuleScope | None:
    if raw is None:
        return None
    try:
        hint = RuleScope.model_validate(raw.model_dump(by_alias=False, exclude_unset=True))
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_scope"}
        ) from exc
    if hint.own_action is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "stage_not_available"})
    return hint


@router.post("/guardrails/interpret", response_model=GuardrailDraftDTO)
async def guardrail_interpret(
    body: GuardrailInterpretRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> GuardrailDraftDTO:
    """Free text read as a rule: the instant parser, else the interpreter
    (a small model; it only proposes). Writes nothing; the draft is never
    accepted. 422 `not_understood` when neither reads it. Scoped like the
    catalog (`_writable_connections`)."""
    tenant_id = actor.principal.tenant_id
    connections = await _writable_connections(db, request, actor, body)
    hint = _scope_hint(body.scope_hint)
    if hint is not None and hint.connection is not None and hint.connection not in connections:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_scope"})
    catalog = await action_catalog(db, tenant_id=tenant_id, connections=connections)
    draft = parse_instant(
        body.text,
        catalog=catalog,
        scope_hint=hint,
        internal_domains=await internal_domains(db, tenant_id=tenant_id),
    )
    if draft is None:
        # `_writable_connections` checked the agent: its model reads the text.
        agent = await db.get(m.Agent, body.agent_id) if body.agent_id is not None else None
        try:
            draft = await interpret_rule_text(
                db,
                tenant_id=tenant_id,
                model_agent=agent,
                text=body.text,
                catalog=catalog,
                scope_hint=hint,
            )
        except GuardrailNotUnderstood as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "not_understood"}
            ) from exc
    found = check_rule(draft.rule, catalog)
    info = RuleStatusInfoDTO(check=found.check, detail=dict(found.detail))
    return GuardrailDraftDTO(
        draft=RuleDTO.model_validate(
            {**draft.rule.model_dump(mode="json"), "status": info.model_dump(), "locked": False}
        ),
        understood_as={"de": draft.understood_as_de, "en": draft.understood_as_en},
        via=draft.via,
        hints=list(draft.hints),
    )
