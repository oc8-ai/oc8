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
status went stale (`status.needs_refresh`). A rule's status carries its
real-example test's evidence (`RuleStatusInfoDTO.check_path`, typed as
`RuleEvidenceDTO`: per record condition the read tool, the example's id,
the compared value and when) only for a caller who may edit the agent (the
predicate `authorize_agent_write` enforces): the compared value is the
record's, so a viewer gets null.

The wire format is camelCase (a check path's `readTool`, `fromCall`, ...;
an own action's `id`, `label`, `connection`, `tool`, `match`), stored
snake_case; argument names inside a check path's `fromCall`, `fixed` and
`callGuard` and an own action's `match` paths pass through unchanged. Own
actions are listed under their connection as rows of their own
(`ownActionId`), and a rule on an own action counts on that row only.
Every check (`/guardrails/check`, the interpreter's draft) is given the own
actions the rules may name: the request's when it sends `ownActions` (the
editor's current ones), else the agent's working copy's and published
version's.

Setting up a record rule, on an agent the caller may edit
(`authorize_agent_write` first, as `PUT`):

- `POST .../guardrails/record-fields` -- the record fields a rule on a tool
  can compare, each with the check path that reads it
  (`record_source.field_options_read`), audited with how the read went;
- `POST .../guardrails/record-check-path` -- the check path that reads the
  record a call of a tool acts on (`record_source.base_check_path`, from the
  capa's seam; the entity fixed and guarded), for the sample and, with the
  chosen field, for the rule; nothing is read and no read is counted, 422
  `no_record_lookup` / `entity_required` when there is none;
- `POST .../guardrails/record-sample` -- the field names and types of an
  example record as a check path reads it (`record_source.sample_fields`),
  read without the seam's field list so the system answers with its
  default fields; **never a value** (owner decision D1);
- `POST .../guardrails/record-value` -- the value of the chosen field of
  the example record, and nothing else (`record_source.record_value`);
- `POST .../guardrails/rules/{rule_id}/retest` -- test a record rule again,
  optionally on the person's example and, for a check path that takes its
  entity from each call, the person's entity (`status.retest`; 204);
- `POST .../guardrails/own-action` -- a person's words read as an own
  action (`guardrail_interpret.interpret_own_action`): a draft, never saved.

Nothing of a record is stored or logged. Each setup read is audited
(`agent.guardrail_setup_read`: the actor, the agent, the connection, the
read tool, the entity when the check path fixes it, the field for
`record-value` and the outcome code -- neither the example's id nor a value
of the record), on a session of its own so a refused
or failed read is audited too; a retest as
`agent.guardrail_rule.retested` (rule, read tools, entity
capped at 64 characters, outcome).
They answer 404 for
an agent the caller cannot edit; 422 `read_not_allowed` for a read the
agent may not make on its own (`SetupReadRefused`; 422 `personal_login`
when the agent acts with each person's own login, 422 `no_data_access` when
the caller may not see the record: nothing is read then, for
`record-sample` either), 502 `read_failed` when the system did not
answer, 422 `record_unusable` (`reason`) when it did not answer with that
record (`record-value` as `record-sample`), 422
`invalid_example_id` for a retest example that is neither an integer nor
a text of 1 to 64 characters, 422 `invalid_entity` for a retest entity
that is not a technical name, 422 `not_understood` / 503
`interpreter_unavailable` for words the interpreter cannot read. The reads
(and `retest`, which schedules one) share a per-agent budget,
`SETUP_READS_PER_WINDOW` per `SETUP_READ_WINDOW_S` with the Copilot's
(429 with `Retry-After`), shared by every API process (in-process when
Redis fails); the budget and the audit are
`guardrails.setup_audit`'s.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Annotated, Any, Final, cast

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
from oc8.authz import pdp
from oc8.authz.authority import authority_for_principal, tenant_wide_read
from oc8.authz.permissions import AGENT, DEPARTMENT, MANAGE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    InterpreterUnavailable,
    interpret_own_action,
    interpret_rule_text,
)
from oc8.data_rights.releases import shared_names
from oc8.departments.repo import personal_content_hidden
from oc8.guardrails.catalog import (
    ActionEntry,
    AdminRow,
    ConnectionActions,
    FieldOption,
    action_catalog,
    admin_frame_of,
    admin_rows,
    admin_rule_ids,
    internal_domains,
)
from oc8.guardrails.evaluate import in_effect, kinds_of, rule_applies, static_state, stricter
from oc8.guardrails.instant import parse_instant
from oc8.guardrails.lookup import TESTED_ENTITIES
from oc8.guardrails.model import (
    STATE_RANK,
    CheckPath,
    GuardrailRule,
    GuardrailSet,
    OwnAction,
    RuleScope,
    RuleStatus,
    State,
    parse_guardrails,
    rule_hash,
    rule_misfits,
)
from oc8.guardrails.own_actions import check as own_action_check
from oc8.guardrails.record_source import (
    NoCheckPath,
    RecordUnusable,
    base_check_path,
    field_options_read,
    fixed_entity,
    may_see_evidence,
    record_value,
    sample_fields,
)
from oc8.guardrails.runtime import assigned_policies
from oc8.guardrails.save import save_guardrails
from oc8.guardrails.setup_audit import (
    RETESTED_AUDIT,
    SETUP_READ_AUDIT,
    SetupActor,
    audited,
    read_resource,
    take_setup_read,
)
from oc8.guardrails.setup_read import (
    NO_DATA_ACCESS,
    PERSONAL_LOGIN,
    SetupReadFailed,
    SetupReadRefused,
)
from oc8.guardrails.status import (
    ASKED_BY,
    InvalidEntity,
    InvalidExampleId,
    agent_catalog,
    check_rule,
    needs_refresh,
    own_actions_of,
    retest,
    schedule_refresh,
    stored_statuses,
)
from oc8.guardrails.validate import RuleRefused, needs_reconfirm
from oc8.models.core import DEPARTMENT_KIND_PERSONAL
from oc8.schemas.dto import (
    ActionDTO,
    AdminRowDTO,
    AgentGuardrailsDTO,
    CheckPathDTO,
    ConnectionActionsDTO,
    FieldOptionDTO,
    GuardrailCatalogDTO,
    GuardrailDraftDTO,
    OwnActionDraftDTO,
    OwnActionDTO,
    RecordValueDTO,
    RuleDTO,
    RuleEvidenceDTO,
    RuleStatusDTO,
    RuleStatusInfoDTO,
    SampleFieldDTO,
    SuggestionDTO,
)
from oc8.schemas.requests import (
    GuardrailCatalogRequest,
    GuardrailCheckRequest,
    GuardrailInterpretRequest,
    GuardrailOwnActionRequest,
    GuardrailRecordCheckPathRequest,
    GuardrailRecordFieldsRequest,
    GuardrailRecordReadRequest,
    GuardrailRecordValueRequest,
    GuardrailRetestRequest,
    GuardrailSetRequest,
    OwnActionIn,
)

router = APIRouter()
logger = logging.getLogger(__name__)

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
    "shared_name": "shared_name",
}


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")


async def _editable_agent(
    db: DbSession, request: Request, actor: HumanActor, agent_id: uuid.UUID
) -> m.Agent:
    """The agent, after `authorize_agent_write` for its department; 404 for
    one the caller cannot edit (as `PUT`)."""
    agent = await db.get(m.Agent, agent_id)
    if (
        agent is None
        or agent.deleted_at is not None
        or agent.is_tenant_assistant
        or agent.tenant_id != actor.principal.tenant_id
    ):
        raise _not_found()
    await authorize_agent_write(request, db, actor, agent.department_id, not_found=_not_found())
    return agent


async def _assigned_connections(db: DbSession, agent: m.Agent) -> set[str]:
    """The connections assigned to the agent (`runtime.assigned_policies`)."""
    dept = await db.get(m.Department, agent.department_id)
    frame = dict(dept.frame or {}) if dept is not None else {}
    narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
    return {k for k, p in assigned_policies(frame, narrowing).items() if p.enabled}


# -- DTOs -------------------------------------------------------------------------


def _field_dto(option: FieldOption) -> FieldOptionDTO:
    return FieldOptionDTO(
        ref=option.ref.model_dump(),
        label=option.label,
        type=option.type,
        ops=list(option.ops),
        enum_values=list(option.enum_values),
        money=option.money,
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
    own_action: OwnAction | None = None,
    single: ActionEntry | None = None,
    name_shared: bool = False,
) -> ActionDTO:
    """The row of `entry`'s tool, or of `own_action` (a call of that tool):
    its state, and the rules that speak for it -- an own action's rules
    count on its own row only, never on its generic tool's. A bulk tool's row
    (`single`: the tool it stands for) is never milder than its single
    tool's."""
    own_id = own_action.id if own_action is not None else None
    verdict = static_state(
        gs,
        statuses,
        connection=connection,
        tool=entry.tool,
        tier=entry.tier,
        right=entry.right,
        own_action=own_id,
        name_shared=name_shared,
    )
    state: State = verdict.state
    source = _STATE_SOURCE.get(verdict.source, "rule")
    admin = _admin_floor(admin_frame, connection, entry)
    if admin is not None and STATE_RANK[admin] >= STATE_RANK[state]:
        state, source = stricter(state, admin), "admin"
    locked = admin == "never"
    if single is not None:
        of_single = _action_dto(
            gs, statuses, admin_frame, connection, single, name_shared=name_shared
        )
        locked = locked or of_single.locked
        theirs = cast(State, of_single.state)
        if STATE_RANK[theirs] > STATE_RANK[state]:
            state, source = theirs, of_single.state_source
    kinds = frozenset().union(*(kinds_of(tier, entry.right) for tier in entry.tiers))
    known_own = frozenset(a.id for a in gs.own_actions)
    calls_own = frozenset() if own_id is None else frozenset({own_id})
    count = sum(
        1
        for r in gs.rules
        if any(
            rule_applies(
                r,
                connection=connection,
                tool=tool,
                kinds=kinds,
                own_actions=calls_own,
                known_own=known_own,
            )
            for tool in (entry.tool, *((single.tool,) if single is not None else ()))
        )
    )
    return ActionDTO(
        tool=entry.tool,
        label=own_action.label if own_action is not None else entry.label,
        kind=entry.kind,
        tier=entry.tier,
        right=entry.right,
        state=state,
        state_source=source,
        rule_count=count,
        locked=locked,
        fields=[_field_dto(f) for f in entry.fields],
        own_action_id=own_id,
        skipped_tier=entry.skipped_tier,
    )


def _own_action_rows(
    catalog: ConnectionActions,
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    admin_frame: Mapping[str, Any] | None,
    *,
    name_shared: bool,
) -> list[ActionDTO]:
    """A row per own action of `gs` on this connection whose tool the
    catalog lists, with that tool's kind, tier and right."""
    tools = {a.tool: a for a in catalog.actions}
    return [
        _action_dto(
            gs,
            statuses,
            admin_frame,
            catalog.connection,
            tools[action.tool],
            action,
            name_shared=name_shared,
        )
        for action in gs.own_actions
        if action.connection == catalog.connection and action.tool in tools
    ]


def _connection_dto(
    catalog: ConnectionActions,
    gs: GuardrailSet,
    statuses: Mapping[str, RuleStatus],
    admin_frame: Mapping[str, Any] | None,
    *,
    name_shared: bool = False,
) -> ConnectionActionsDTO:
    by_tool = {a.tool: a for a in catalog.actions}
    return ConnectionActionsDTO(
        connection=catalog.connection,
        label=catalog.label,
        actions=[
            *(
                _action_dto(
                    gs,
                    statuses,
                    admin_frame,
                    catalog.connection,
                    a,
                    single=by_tool.get(a.single or ""),
                    name_shared=name_shared,
                )
                for a in catalog.actions
            ),
            *_own_action_rows(catalog, gs, statuses, admin_frame, name_shared=name_shared),
        ],
        connection_fields=[_field_dto(f) for f in catalog.connection_fields],
        schema_known=catalog.schema_known,
        capa=catalog.capa,
        selbststaendig_suggestions=[
            SuggestionDTO(
                key=s.key,
                state=s.state,
                tools=list(s.tools),
                reason_en=s.reason_en,
                reason_de=s.reason_de,
            )
            for s in catalog.suggestions
        ],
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
    may_edit: bool,
    evidence: list[RuleEvidenceDTO] | None = None,
    sees_example: bool = False,
    catalog: Sequence[ConnectionActions] = (),
) -> RuleDTO:
    """The rule and its status; the test evidence and the entities the rule
    was tested on only for a caller who may edit the agent (`may_edit`, the
    predicate `authorize_agent_write` enforces), the person's example and
    entity only for an editor who may see that record (`sees_example`,
    `_may_see_example`). `evidence`: as `_shown_evidence` leaves it. For an
    editor, the "how" names the tested entities a check path that takes its
    entity from the call is limited to."""
    digest = rule_hash(rule)
    status_ = (
        RuleStatus(rule_hash=row.rule_hash, check=row.check, detail=dict(row.detail or {}))  # type: ignore[arg-type]
        if row is not None
        else None
    )
    detail = dict(row.detail or {}) if row is not None else {}
    detail.pop(ASKED_BY, None)
    if not (may_edit and sees_example):
        # The person's example names a record, and its entity the kind of
        # record.
        detail.pop("example_id", None)
        detail.pop("entity", None)
    if not may_edit:
        detail.pop(TESTED_ENTITIES, None)
    else:
        _scope_how(detail)
    info = RuleStatusInfoDTO(
        check=row.check if row is not None else "pending",
        detail=detail,
        interpretation=row.interpretation if row is not None else None,
        in_effect=in_effect(rule, status_) and (rule.id, digest) in published,
        needs_reconfirm=needs_reconfirm(rule),
        check_path=evidence if may_edit else None,
        entity_from_call=_entity_from_call(rule, catalog),
    )
    return RuleDTO.model_validate(
        {**rule.model_dump(mode="json"), "status": info.model_dump(), "locked": locked}
    )


def _entity_from_call(rule: GuardrailRule, catalog: Sequence[ConnectionActions]) -> bool:
    """Whether a record condition's check path takes its entity from the
    call: it takes the argument the rule's connection's seam names the
    entity with (`record_lookup.entity_arg`) from the call. False on a
    connection without a seam, where a person's entity could not be used."""
    conn = next((c for c in catalog if c.connection == rule.scope.connection), None)
    spec = conn.record_lookup if conn is not None else None
    if spec is None or spec.entity_arg is None:
        return False
    return any(
        spec.entity_arg in c.field.check_path.from_call
        for c in rule.conditions
        if c.field.check_path is not None
    )


def _scope_how(detail: dict[str, Any]) -> None:
    """Add to a checkable rule's "how" the entities its check paths that
    take the entity from the call were tested on: it applies to those only."""
    tested = detail.get(TESTED_ENTITIES)
    if not isinstance(tested, list) or not tested:
        return
    names = ", ".join(str(e) for e in tested)
    if isinstance(detail.get("how"), str):
        detail["how"] += f"; gilt nur für die getesteten Datensatz-Arten: {names}"
    if isinstance(detail.get("how_en"), str):
        detail["how_en"] += f"; applies only to the kinds of record tested: {names}"


def _evidence(raw: Any) -> list[RuleEvidenceDTO] | None:
    """A status row's evidence (`{"conditions": [...]}`), typed; an item that
    does not fit is left out. None without any."""
    items = raw.get("conditions") if isinstance(raw, Mapping) else None
    if not isinstance(items, list):
        return None
    out: list[RuleEvidenceDTO] = []
    for item in items:
        try:
            out.append(RuleEvidenceDTO.model_validate(item))
        except ValidationError:
            continue
    return out


def _admin_frame(dept: m.Department | None) -> Mapping[str, Any] | None:
    """A personal agent's closed department frame (`admin_frame_of`); none
    for anybody else: only a personal agent's page shows the admin's rows."""
    if dept is None or dept.kind != DEPARTMENT_KIND_PERSONAL:
        return None
    return admin_frame_of(dept)


async def _published_set(db: DbSession, agent: m.Agent) -> GuardrailSet | None:
    """The published version's rule set; None without one."""
    if agent.current_version_id is None:
        return None
    version = await db.get(m.AgentVersion, agent.current_version_id)
    if version is None:
        return None
    stored = version_payload(version).get("guardrails")
    if not stored:
        return None
    return parse_guardrails(stored, strict=False)


async def _published(db: DbSession, agent: m.Agent) -> set[tuple[str, str]]:
    """(rule id, hash) of every rule of the published version."""
    gs = await _published_set(db, agent)
    return {(r.id, rule_hash(r)) for r in gs.rules} if gs is not None else set()


async def _agent_own_actions(db: DbSession, agent: m.Agent) -> list[OwnAction]:
    """The own actions of the agent's working copy and published version,
    each id once (an id pins one signature)."""
    working = parse_guardrails(agent.guardrails or None, strict=False)
    return own_actions_of(working, await _published_set(db, agent))


def _submitted_own_actions(items: Sequence[OwnActionIn]) -> list[OwnAction]:
    """The request's own actions that are valid; an invalid one is left out
    (a rule naming it is `unknown_own_action`)."""
    out: list[OwnAction] = []
    for item in items:
        try:
            out.append(
                OwnAction.model_validate(item.model_dump(by_alias=False, exclude_unset=True))
            )
        except ValidationError:
            continue
    return out


async def _shown_evidence(
    db: DbSession,
    agent: m.Agent,
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus | None,
    *,
    member_id: uuid.UUID,
) -> list[RuleEvidenceDTO] | None:
    """The rule's test evidence for an editor: the example names a record and
    the compared value is that record's, so both are left out for one who may
    not see it."""
    found = _evidence(row.check_path) if row is not None else None
    return found and [
        item
        if await may_see_evidence(db, agent, rule, item.model_dump(), member_id=member_id)
        else item.model_copy(update={"value": None, "example_id": None})
        for item in found
    ]


async def _may_see_example(
    db: DbSession,
    agent: m.Agent,
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus | None,
    *,
    member_id: uuid.UUID,
) -> bool:
    """Whether an editor may see the example (and entity) a person chose for
    the rule's test: the record, judged as `_shown_evidence` judges a tested
    one, by every condition that reads it. An entity without an example names
    no record to judge, so it is nobody's to see."""
    detail = (row.detail or {}) if row is not None else {}
    if detail.get("example_id") is None:
        return False
    chosen = {"example_id": detail["example_id"], "entity": detail.get("entity")}
    reads = [i for i, c in enumerate(rule.conditions) if c.field.source == "record"]
    for index in reads:
        item = {**chosen, "index": index}
        if not await may_see_evidence(db, agent, rule, item, member_id=member_id):
            return False
    return bool(reads)


async def guardrails_dto(
    db: DbSession, agent: m.Agent, *, may_edit: bool, member_id: uuid.UUID
) -> AgentGuardrailsDTO:
    """The agent's working-copy rules with their statuses, its actions and
    the admin's rows, for the member who asks; the test evidence only when
    `may_edit`."""
    dept = await db.get(m.Department, agent.department_id)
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
    connections = sorted(await _assigned_connections(db, agent))
    catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)
    shared = await shared_names(db, agent.tenant_id, connections)
    return AgentGuardrailsDTO(
        basic=gs.basic,
        own_actions=[
            OwnActionDTO.model_validate(a.model_dump(mode="json")) for a in gs.own_actions
        ],
        rules=[
            _rule_dto(
                r,
                current.get(r.id),
                published=published,
                locked=r.id in locked,
                may_edit=may_edit,
                evidence=(
                    await _shown_evidence(db, agent, r, current.get(r.id), member_id=member_id)
                    if may_edit
                    else None
                ),
                sees_example=may_edit
                and await _may_see_example(db, agent, r, current.get(r.id), member_id=member_id),
                catalog=catalog,
            )
            for r in gs.rules
        ],
        actions=[
            _connection_dto(c, gs, statuses, admin_frame, name_shared=c.connection in shared)
            for c in catalog
        ],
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
    return await guardrails_dto(db, agent, may_edit=may_edit, member_id=actor.member.id)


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
    principal = actor.principal
    try:
        await save_guardrails(
            db,
            agent,
            body.to_storage(),
            actor_type="operator",
            actor_id=actor.member.id,
            by=principal.subject,
            principal=principal,
        )
    except RuleRefused as exc:
        raise refuse_rule(exc) from exc
    return await guardrails_dto(db, agent, may_edit=True, member_id=actor.member.id)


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
        agent = await _editable_agent(db, request, actor, body.agent_id)
        allowed = await _assigned_connections(db, agent)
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


def _checked(
    index: int,
    raw: Any,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction],
) -> RuleStatusDTO:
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
    found = check_rule(rule, catalog, own_actions)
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
    catalog (`_writable_connections`). Own actions: the request's when it
    sends `ownActions`, else the agent's working copy's and published
    version's when it names one (`_request_own_actions`)."""
    connections = await _writable_connections(db, request, actor, body)
    catalog = await action_catalog(db, tenant_id=actor.principal.tenant_id, connections=connections)
    sent = body.own_actions if "own_actions" in body.model_fields_set else None
    own = await _request_own_actions(db, body.agent_id, sent)
    raws = [r.model_dump(by_alias=False, exclude_unset=True) for r in body.rules]
    return [_checked(i, raw, catalog, own) for i, raw in enumerate(raws)]


async def _request_own_actions(
    db: DbSession, agent_id: uuid.UUID | None, sent: Sequence[OwnActionIn] | None = None
) -> list[OwnAction]:
    """The own actions a check may resolve: the request's when it sends any
    list (the editor's current ones; an own action deleted there is gone),
    else the agent's working copy's and published version's
    (`_writable_connections` checked the agent)."""
    if sent is not None:
        return _submitted_own_actions(sent)
    agent = await db.get(m.Agent, agent_id) if agent_id is not None else None
    return await _agent_own_actions(db, agent) if agent is not None else []


def _scope_hint(raw: Any) -> RuleScope | None:
    if raw is None:
        return None
    try:
        return RuleScope.model_validate(raw.model_dump(by_alias=False, exclude_unset=True))
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_scope"}
        ) from exc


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
    own = await _request_own_actions(db, body.agent_id)
    if hint is not None and hint.own_action is not None:
        # The hint's own action is one of the agent's, on the hint's tool.
        action = next((a for a in own if a.id == hint.own_action), None)
        if action is None or (action.connection, action.tool) != (hint.connection, hint.tool):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_scope"})
    # On an own action, the parsers read the text for its tool and put the
    # draft on the own action (`instant.onto_own_action`), or do not
    # understand it.
    catalog = await action_catalog(db, tenant_id=tenant_id, connections=connections)
    draft = parse_instant(
        body.text,
        catalog=catalog,
        scope_hint=hint,
        internal_domains=await internal_domains(db, tenant_id=tenant_id),
        own_actions=own,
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
                own_actions=own,
            )
        except GuardrailNotUnderstood as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "not_understood"}
            ) from exc
    rule = draft.rule
    de, en = draft.understood_as_de, draft.understood_as_en
    found = check_rule(rule, catalog, own)
    info = RuleStatusInfoDTO(check=found.check, detail=dict(found.detail))
    return GuardrailDraftDTO(
        draft=RuleDTO.model_validate(
            {**rule.model_dump(mode="json"), "status": info.model_dump(), "locked": False}
        ),
        understood_as={"de": de, "en": en},
        via=draft.via,
        hints=list(draft.hints),
    )


# -- setting up a record rule or an own action ------------------------------------


async def _take_setup_read(agent: m.Agent) -> None:
    """Count one setup read for the agent; 429 with `Retry-After` when its
    budget for the window is used up."""
    wait = await take_setup_read(tenant_id=agent.tenant_id, agent_id=agent.id)
    if wait is not None:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {"error": "too_many_reads"},
            headers={"Retry-After": str(wait)},
        )


async def _assigned(db: DbSession, agent: m.Agent, connection: str) -> None:
    """422 `unknown_connection` unless `connection` is assigned to the agent."""
    if connection not in await _assigned_connections(db, agent):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "unknown_connection"})


def _check_path(raw: Mapping[str, Any]) -> CheckPath:
    try:
        return CheckPath.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_check_path"}
        ) from exc


def _read_refused(exc: Exception) -> HTTPException:
    """The answer for a setup read that did not give the record; never the
    far system's words."""
    if isinstance(exc, SetupReadRefused):
        # `personal_login`: the agent acts with each person's own login.
        # `no_data_access`: the caller may not see the record.
        known = exc.reason in (PERSONAL_LOGIN, NO_DATA_ACCESS)
        error = exc.reason if known else "read_not_allowed"
        return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": error})
    if isinstance(exc, RecordUnusable):
        return HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            {"error": "record_unusable", "reason": exc.reason},
        )
    if isinstance(exc, SetupReadFailed):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, {"error": "read_failed"})
    # A ValueError: no field or no usable example id; nothing was read.
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_check_path"})


_ID_MAX: Final = 64


def _setup_actor(actor: HumanActor) -> SetupActor:
    return SetupActor(actor_type="operator", actor_id=actor.member.id, principal=actor.principal)


def _http_outcome(exc: HTTPException) -> str:
    detail = exc.detail
    if isinstance(detail, Mapping):
        if detail.get("error") == "record_unusable":
            return str(detail.get("reason"))
        return str(detail.get("error"))
    return "not_found" if exc.status_code == status.HTTP_404_NOT_FOUND else "internal_error"


def _outcome(exc: Exception) -> str:
    return _http_outcome(exc) if isinstance(exc, HTTPException) else "internal_error"


@asynccontextmanager
async def _audited(
    actor: HumanActor,
    agent: m.Agent,
    action: str,
    resource: dict[str, Any],
    *,
    ok_db: DbSession | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """`setup_audit.audited` for an endpoint: a refusal's outcome is its
    code (`_http_outcome`)."""
    async with audited(
        _setup_actor(actor), agent, action, resource, ok_db=ok_db, outcome_of=_outcome
    ) as audit:
        yield audit


async def _read_entity(db: DbSession, agent: m.Agent, connection: str, cp: CheckPath) -> str | None:
    """The entity `cp` reads when it fixes one (the capa's seam says which
    argument names it), for the audit; None when that cannot be told."""
    try:
        found = await action_catalog(db, tenant_id=agent.tenant_id, connections=[connection])
        return fixed_entity(cp, found[0].record_lookup) if found else None
    except Exception as exc:
        logger.warning("guardrails: no entity for a setup read's audit: %s", type(exc).__name__)
        return None


@router.post("/agents/{agent_id}/guardrails/record-fields", response_model=list[FieldOptionDTO])
async def guardrail_record_fields(
    agent_id: uuid.UUID,
    body: GuardrailRecordFieldsRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> list[FieldOptionDTO]:
    """The record fields a rule on `tool` can compare, each with the check
    path that reads it (`record_source.field_options_read`); `[]` when the
    system lists none (the picker then reads a sample). Audited with how the
    read went and the schema resource read."""
    agent = await _editable_agent(db, request, actor, agent_id)
    resource = read_resource(
        agent, "record_fields", body.connection, tool=body.tool, entity=body.entity
    )
    async with _audited(actor, agent, SETUP_READ_AUDIT, resource) as audit:
        await _assigned(db, agent, body.connection)
        await _take_setup_read(agent)
        found = await field_options_read(
            db, agent, connection=body.connection, tool=body.tool, entity=body.entity
        )
        audit["read_tool"] = found.resource
        audit["outcome"] = found.outcome
    return [_field_dto(o) for o in found.options]


@router.post("/agents/{agent_id}/guardrails/record-check-path", response_model=CheckPathDTO)
async def guardrail_record_check_path(
    agent_id: uuid.UUID,
    body: GuardrailRecordCheckPathRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> CheckPathDTO:
    """The check path that reads the record a call of `tool` acts on, from
    the capa's `record_lookup` seam (`record_source.base_check_path`): the
    entity fixed with a matching call guard; its field the record object,
    or `field` once the person chose one. Nothing is read, so no read is
    counted; audited (outcome `check_path_only`). 422 `no_record_lookup`
    without a seam that can build one, `entity_required` when the seam
    names an entity and none was given, `invalid_check_path` for a field
    outside the record."""
    agent = await _editable_agent(db, request, actor, agent_id)
    resource = read_resource(
        agent, "record_check_path", body.connection, tool=body.tool, entity=body.entity
    )
    async with _audited(actor, agent, SETUP_READ_AUDIT, resource) as audit:
        await _assigned(db, agent, body.connection)
        found = await action_catalog(db, tenant_id=agent.tenant_id, connections=[body.connection])
        conn = next((c for c in found if c.connection == body.connection), None)
        try:
            if conn is None:
                raise NoCheckPath("no_record_lookup")
            cp = base_check_path(conn, body.tool, entity=body.entity, field=body.field)
        except NoCheckPath as exc:
            error = "invalid_check_path" if exc.reason == "invalid_field" else exc.reason
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": error}) from None
        audit["read_tool"] = cp.read_tool
        audit["field"] = body.field
        audit["outcome"] = "check_path_only"
    return CheckPathDTO.model_validate(cp.model_dump(mode="json"))


@router.post("/agents/{agent_id}/guardrails/record-sample", response_model=list[SampleFieldDTO])
async def guardrail_record_sample(
    agent_id: uuid.UUID,
    body: GuardrailRecordReadRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> list[SampleFieldDTO]:
    """The field names and types of record `exampleId` as `checkPath` reads
    it (`record_source.sample_fields`, read without the seam's field list):
    never a value (D1). 422 `no_data_access`, with nothing read, when the
    caller may not see it.
    `checkPath.field` may be empty. Nothing of the
    record is stored; the request is audited (without any value)."""
    agent = await _editable_agent(db, request, actor, agent_id)
    resource = read_resource(agent, "record_sample", body.connection)
    async with _audited(actor, agent, SETUP_READ_AUDIT, resource) as audit:
        await _assigned(db, agent, body.connection)
        raw = body.check_path.model_dump(by_alias=False, exclude_unset=True)
        if not raw.get("field"):
            # The sample lists every field; the check path only says how to read.
            raw["field"] = raw.get("response_id")
        cp = _check_path(raw)
        audit["read_tool"] = cp.read_tool
        audit["entity"] = await _read_entity(db, agent, body.connection, cp)
        await _take_setup_read(agent)
        try:
            found = await sample_fields(
                db,
                agent,
                connection=body.connection,
                check_path=cp,
                example_id=body.example_id,
                member_id=actor.member.id,
            )
        except (SetupReadRefused, SetupReadFailed, RecordUnusable, ValueError) as exc:
            raise _read_refused(exc) from None
    return [SampleFieldDTO(path=f.path, type=f.type) for f in found]


@router.post("/agents/{agent_id}/guardrails/record-value", response_model=RecordValueDTO)
async def guardrail_record_value(
    agent_id: uuid.UUID,
    body: GuardrailRecordValueRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> RecordValueDTO:
    """The value of `checkPath.field` of record `exampleId` and nothing else
    of it (`record_source.record_value`, as a `boolean` condition reads it
    when asked); `type` null when the value is doubt. 422 `no_data_access`
    when the caller may not see it, 422
    `invalid_check_path` without a field, `record_unusable` as the sample
    for another record. Nothing of the record is stored; the request is
    audited (the field's path, never its value)."""
    agent = await _editable_agent(db, request, actor, agent_id)
    resource = read_resource(agent, "record_value", body.connection)
    async with _audited(actor, agent, SETUP_READ_AUDIT, resource) as audit:
        await _assigned(db, agent, body.connection)
        raw = body.check_path.model_dump(by_alias=False, exclude_unset=True)
        field = raw.get("field")
        if not isinstance(field, str) or not field.strip():
            audit["outcome"] = "field_required"
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_check_path"}
            )
        cp = _check_path(raw)
        audit["read_tool"] = cp.read_tool
        audit["field"] = cp.field
        audit["entity"] = await _read_entity(db, agent, body.connection, cp)
        await _take_setup_read(agent)
        try:
            found = await record_value(
                db,
                agent,
                connection=body.connection,
                check_path=cp,
                example_id=body.example_id,
                member_id=actor.member.id,
                boolean=body.boolean,
            )
        except (SetupReadRefused, SetupReadFailed, RecordUnusable, ValueError) as exc:
            raise _read_refused(exc) from None
    return RecordValueDTO(path=found.path, type=found.type, value=found.value)


@router.post(
    "/agents/{agent_id}/guardrails/rules/{rule_id}/retest",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def guardrail_retest(
    agent_id: uuid.UUID,
    rule_id: str,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
    body: GuardrailRetestRequest | None = None,
) -> None:
    """Test the working copy's record rule `rule_id` again
    (`status.retest`), on the person's `exampleId` and `entity` when given
    (the entity of a check path that takes it from each call): it is
    `pending` until the test passes. 404 for a rule the working copy lacks,
    422 `invalid_example_id` for an example id that is neither an integer
    nor a text of 1 to 64 characters, 422 `invalid_entity` for an entity
    that is not a technical name, 422 `no_record_condition` for a rule
    that reads no record. Audited (`agent.guardrail_rule.retested`) with its
    outcome; a success in the retest's own transaction."""
    agent = await _editable_agent(db, request, actor, agent_id)
    example_id = body.example_id if body is not None else None
    entity = body.entity if body is not None else None
    working = parse_guardrails(agent.guardrails or None, strict=False)
    rule = next((r for r in working.rules if r.id == rule_id), None)
    resource: dict[str, Any] = {
        "agent_id": str(agent.id),
        "rule_id": rule_id[:_ID_MAX],
        "connection": rule.scope.connection if rule is not None else None,
        "read_tools": sorted(
            {
                c.field.check_path.read_tool
                for c in (rule.conditions if rule else [])
                if c.field.check_path
            }
        ),
        "entity": entity[:_ID_MAX] if isinstance(entity, str) else None,
    }
    async with _audited(actor, agent, RETESTED_AUDIT, resource, ok_db=db):
        await _take_setup_read(agent)
        try:
            await retest(
                db,
                agent,
                rule_id,
                member_id=actor.member.id,
                example_id=example_id,
                entity=entity,
            )
        except LookupError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "rule not found") from exc
        except InvalidExampleId as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_example_id"}
            ) from exc
        except InvalidEntity as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "invalid_entity"}
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "no_record_condition"}
            ) from exc


@router.post("/agents/{agent_id}/guardrails/own-action", response_model=OwnActionDraftDTO)
async def guardrail_own_action(
    agent_id: uuid.UUID,
    body: GuardrailOwnActionRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> OwnActionDraftDTO:
    """A person's words read as an own action on one of the agent's
    connections (`connection` when given; `interpret_own_action`, a model
    that only proposes): a draft with its static check, never saved -- the
    person adds it with a `PUT`."""
    agent = await _editable_agent(db, request, actor, agent_id)
    if body.connection is not None:
        await _assigned(db, agent, body.connection)
    catalog = await agent_catalog(db, agent)
    try:
        draft = await interpret_own_action(
            db,
            tenant_id=agent.tenant_id,
            model_agent=agent,
            text=body.text,
            catalog=catalog,
            connection=body.connection,
        )
    except InterpreterUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, {"error": "interpreter_unavailable"}
        ) from exc
    except GuardrailNotUnderstood as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, {"error": "not_understood"}
        ) from exc
    check, detail = own_action_check(draft.action, catalog)
    return OwnActionDraftDTO(
        action=OwnActionDTO.model_validate(draft.action.model_dump(mode="json")),
        understood_as={"de": draft.understood_as_de, "en": draft.understood_as_en},
        check=RuleStatusInfoDTO(check=check, detail=dict(detail)),
    )
