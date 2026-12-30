"""Proposal creation and single-use application."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.authority import resolve_authority
from oc8.authz.scope import scope_for_principal
from oc8.copilot.builder import is_blocked
from oc8.copilot.capabilities import (
    AWAITING_PUBLISH_KEY,
    BOARD_OPERATION_TYPES,
    AgentCreate,
    AgentGuardrailsSet,
    InvalidOperation,
    Operation,
    apply_operation,
    operation_data,
    operation_label,
    operation_references,
    parse_operations,
    refuse_personal_agent,
    target_revision,
)
from oc8.copilot.guardrail_rules import (
    OWN_ACTIONS_KEY,
    REMOVALS_KEY,
    STATUSES_KEY,
    RuleBatch,
    catalog_for,
    describe_changes,
    mark_overridden,
    prepare_batches,
    with_selbststaendig_rules,
)
from oc8.copilot.models import CopilotOperation, CopilotProposal
from oc8.copilot.privacy import oscar_run_members
from oc8.copilot.redaction import carries_secret
from oc8.data_rights.systems import SystemNameTaken
from oc8.guardrails.catalog import internal_domains
from oc8.guardrails.model import GuardrailRule, GuardrailSet, OwnAction, parse_guardrails
from oc8.guardrails.status import agent_catalog
from oc8.guardrails.validate import RuleRefused
from oc8.ids import uuid_or_none

#: What Oscar may propose with `propose_change`. Of any other kind the card says too little
#: for a person to know what they confirm.
OSCARS_KINDS: Final = frozenset(
    {
        "agent.mission.set",
        "trigger.create",
        "plugin.enable",
        "integration.prepare",
        "department.create",
        "agent.create",
        "agent.guardrails.set",
    }
)


class ProposalRejected(ValueError):
    """`reason`: why, when an operation said (`InvalidOperation.reason`: a
    fixed code or a publish hook's refusal -- never submitted text)."""

    #: The refusal about a system's name behind it, which says what to do.
    name_refusal: SystemNameTaken | None = None

    def __init__(self, reason: str | None = None) -> None:
        message = "proposal from Oscar cannot be applied"
        super().__init__(f"{message}: {reason}" if reason else message)
        self.reason = reason


class ProposalNotRejectable(ValueError):
    def __init__(self) -> None:
        super().__init__("proposal from Oscar cannot be rejected")


@dataclass(frozen=True)
class ApplyResult:
    proposal_id: uuid.UUID
    status: str
    #: Agents whose change joined a pending draft: it takes effect only once
    #: that draft is published (`capabilities._publish_copilot_change`).
    awaiting_publish: tuple[uuid.UUID, ...] = ()


async def create_proposal(
    db: AsyncSession,
    actor: Principal,
    operations: object,
    *,
    idempotency_key: uuid.UUID | None = None,
    link: Mapping[str, str] | None = None,
) -> CopilotProposal:
    """`link`: the run and chat it was proposed in (`audit.tool_calls.run_link`)."""
    parsed = parse_operations(operations)
    if any(operation.type in BOARD_OPERATION_TYPES for operation in parsed):
        # Boards reach a tenant only through builder proposals, which apply the
        # department rule (apply, or ask for approval); this path has none.
        raise InvalidOperation("board_builder_only")
    if any(carries_secret(operation_data(operation)) for operation in parsed):
        raise InvalidOperation("secret_value")
    parsed, result = await read_operation_rules(db, actor.tenant_id, parsed)
    proposal = CopilotProposal(
        tenant_id=actor.tenant_id,
        created_by=actor.subject,
        idempotency_key=idempotency_key or uuid.uuid4(),
        result=result,
        run_id=uuid_or_none((link or {}).get("run_id")),
    )
    db.add(proposal)
    await db.flush()
    for ordinal, operation in enumerate(parsed):
        db.add(
            CopilotOperation(
                tenant_id=actor.tenant_id,
                proposal_id=proposal.id,
                ordinal=ordinal,
                operation_type=operation_label(operation.type),
                configuration=operation_data(operation),
                target_revision=await target_revision(db, operation),
            )
        )
    await db.flush()
    # From the actor, not hardcoded: an agent (the tenant Assistant) can create a
    # proposal now, and an audit line that calls that an operator is simply
    # false. `Principal.kind` is the same vocabulary actor_type already uses.
    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type=actor.kind,
        actor_id=uuid_or_none(actor.subject) if actor.kind == "agent" else None,
        category="copilot",
        action="proposal.created",
        resource={
            "proposal_id": str(proposal.id),
            "operation_count": len(parsed),
            **(link or {}),
        },
        principal=actor,
    )
    return proposal


async def read_operation_rules(
    db: AsyncSession, tenant_id: uuid.UUID, parsed: list[Operation]
) -> tuple[list[Operation], dict[str, Any]]:
    """The rules the operations propose as the person will confirm them,
    and the proposal result that records them for the card: each rule's
    status (`guardrail_rules.prepare_batches`: free text read by the parser,
    else the interpreter, against the agent's actions) with the old reading
    of a rule it replaces, every rule it removes
    (`guardrail_rules.describe_changes`) and each own action it adds with
    its check (`guardrail_rules.check_own_actions`). A rule id is used once
    in a proposal."""
    # Every operation's rules under ONE interpreter budget for the proposal.
    batches: list[RuleBatch] = []
    at: list[int] = []
    replaces: dict[str, dict[str, Any]] = {}
    removals: list[dict[str, Any]] = []
    # Each batch's own agent's stored rules, parallel to `at`.
    stored: list[list[GuardrailRule]] = []
    seen: set[str] = set()
    for index, operation in enumerate(parsed):
        own_actions: list[OwnAction] = []
        held_set: GuardrailSet | None = None
        removing: list[str] = []
        if isinstance(operation, AgentGuardrailsSet) and (
            operation.upsert
            or operation.remove
            or operation.own_actions
            or operation.basic == "selbststaendig"
        ):
            agent = await db.get(m.Agent, operation.agentId)
            if agent is None or agent.deleted_at is not None or agent.is_tenant_assistant:
                raise InvalidOperation()
            await refuse_personal_agent(db, operation)
            model_agent = agent
            catalog = await agent_catalog(db, agent)
            held = parse_guardrails(agent.guardrails or None, strict=False)
            held_rules = list(held.rules)
            # Nothing changes unseen: what it replaces and removes, as read now.
            try:
                # "Selbstständig" with what its connections propose for it.
                rules = with_selbststaendig_rules(
                    operation.basic, operation.upsert, catalog, held=held_rules
                )
                replaced, gone = describe_changes(
                    held,
                    upsert=[rule.id for rule in rules],
                    remove=operation.remove,
                    catalog=catalog,
                )
            except RuleRefused as exc:
                raise InvalidOperation(exc.code) from exc
            replaces.update(replaced)
            removals.extend(gone)
            own_actions = list(operation.own_actions)
            held_set = held
            removing = list(operation.remove)
        elif isinstance(operation, AgentCreate) and operation.guardrails is not None:
            dept = await db.get(m.Department, operation.departmentId)
            if dept is None or dept.deleted_at is not None:
                raise InvalidOperation()
            model_agent = None
            held_rules = []
            catalog = await catalog_for(
                db, tenant_id=tenant_id, frame=dict(dept.frame or {}), narrowing={}
            )
            try:
                rules = with_selbststaendig_rules(
                    operation.guardrails.basic, operation.guardrails.rules, catalog
                )
            except RuleRefused as exc:
                raise InvalidOperation(exc.code) from exc
            own_actions = list(operation.guardrails.own_actions)
        else:
            continue
        ids = {rule.id for rule in rules}
        if seen & ids:
            raise InvalidOperation("invalid_rule")
        seen |= ids
        batches.append(
            RuleBatch(
                rules,
                catalog,
                model_agent,
                own_actions=own_actions,
                held=held_set,
                remove=removing,
            )
        )
        at.append(index)
        stored.append(held_rules)
    try:
        prepared = await prepare_batches(
            batches, tenant_id=tenant_id, internal=await internal_domains(db, tenant_id=tenant_id)
        )
    except RuleRefused as exc:
        raise InvalidOperation(exc.code) from exc
    out = list(parsed)
    statuses: dict[str, dict[str, Any]] = {}
    own_statuses: dict[str, dict[str, Any]] = {}
    for index, batch, own, done in zip(at, batches, stored, prepared, strict=True):
        read, found = done.rules, done.statuses
        mark_overridden([*read, *own], found, batch.catalog)
        statuses.update(found)
        own_statuses.update(done.own_actions)
        operation = parsed[index]
        if isinstance(operation, AgentGuardrailsSet):
            out[index] = operation.model_copy(update={"upsert": read})
        else:
            assert isinstance(operation, AgentCreate) and operation.guardrails is not None
            guardrails = operation.guardrails.model_copy(update={"rules": read})
            out[index] = operation.model_copy(update={"guardrails": guardrails})
    for rule_id, old in replaces.items():
        if rule_id in statuses:
            statuses[rule_id] = {**statuses[rule_id], "replaces": old}
    result: dict[str, Any] = {}
    if statuses:
        result[STATUSES_KEY] = statuses
    if removals:
        result[REMOVALS_KEY] = removals
    if own_statuses:
        result[OWN_ACTIONS_KEY] = own_statuses
    return out, result


async def _is_stale(db: AsyncSession, operation: CopilotOperation) -> bool:
    try:
        # A stored operation this registry no longer knows (the retired
        # `agent.guardrail.set`) is refused, never applied: fail closed.
        parsed = parse_operations([operation.configuration])[0]
        return operation.target_revision != await target_revision(db, parsed, lock_for_apply=True)
    except InvalidOperation:
        return True


async def _may_write_rules(
    db: AsyncSession, operations: list[CopilotOperation], actor: Principal
) -> bool:
    """Whether `actor` may edit every agent whose rules the proposal changes
    -- the agent-write rule `PUT /agents/{id}/guardrails` enforces
    (`api.deps.agent_write_allowed`)."""
    from oc8.api.deps import agent_write_allowed

    targets = [
        o.configuration.get("agentId")
        for o in operations
        if o.operation_type == "agent.guardrails.set"
    ]
    if not targets:
        return True
    try:
        _member, scope = await scope_for_principal(db, actor)
    except PermissionError:
        return False
    authority = await resolve_authority(db, actor)
    for raw in targets:
        try:
            agent = await db.get(m.Agent, uuid.UUID(str(raw)))
        except ValueError:
            return False
        dept = await db.get(m.Department, agent.department_id) if agent is not None else None
        if (
            agent is None
            or dept is None
            or not agent_write_allowed(
                kind=dept.kind, department_id=dept.id, scope=scope, authority=authority
            )
        ):
            return False
    return True


async def _by_an_agent(db: AsyncSession, proposal: CopilotProposal) -> bool:
    """Whether Oscar proposed it, not a person or an outside program: only his carry a run,
    and those from before runs were kept name him as their author."""
    if proposal.run_id is not None:
        return True
    author = uuid_or_none(proposal.created_by)
    return author is not None and await db.get(m.Agent, author) is not None


async def readable_proposals(
    db: AsyncSession, proposals: Collection[CopilotProposal], reader: Principal
) -> list[CopilotProposal]:
    """Those `reader` may know of. One Oscar made in somebody's chat is that person's alone,
    whatever others may manage (`copilot.privacy`): it may be worded from their own data, and
    they never sent it to anybody. One whose person is not known is nobody's. Those of people
    and outside programs are read as before."""
    members = await oscar_run_members(db, {p.run_id for p in proposals if p.run_id is not None})
    try:
        member, _scope = await scope_for_principal(db, reader)
    except PermissionError:
        member = None
    out: list[CopilotProposal] = []
    for proposal in proposals:
        if await _by_an_agent(db, proposal):
            whose = members.get(proposal.run_id) if proposal.run_id is not None else None
            if whose is None or member is None or whose != member.id:
                continue
        out.append(proposal)
    return out


async def refusal_of(
    db: AsyncSession,
    proposal: CopilotProposal,
    operations: Collection[CopilotOperation],
    *,
    blocked: bool,
) -> str | None:
    """Why a draft cannot be applied, whoever asks; it can still be rejected. `blocked`:
    whether it is among the `closed_proposals`, asked once for a list."""
    if blocked:
        return "system_blocked"
    if any(carries_secret(operation.configuration) for operation in operations):
        return "secret_value"
    if any(
        operation.operation_type not in OSCARS_KINDS for operation in operations
    ) and await _by_an_agent(db, proposal):
        # From before `propose_change` was held to them.
        return "kind_not_offered"
    return None


async def reject_proposal(
    db: AsyncSession, proposal_id: uuid.UUID, actor: Principal
) -> CopilotProposal:
    """Reject a draft without calling any capability applier."""
    proposal = await db.get(CopilotProposal, proposal_id)
    if proposal is None or proposal.status != "draft" or proposal.kind != "operations":
        raise ProposalNotRejectable()
    if not await readable_proposals(db, [proposal], actor):
        raise ProposalNotRejectable()
    proposal.status = "rejected"
    proposal.applied_by = actor.subject
    proposal.revision += 1
    await db.flush()
    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="copilot",
        action="proposal.rejected",
        resource={"proposal_id": str(proposal.id)},
        principal=actor,
    )
    return proposal


async def apply_proposal(db: AsyncSession, proposal_id: uuid.UUID, actor: Principal) -> ApplyResult:
    proposal = await db.get(CopilotProposal, proposal_id)
    if proposal is None or proposal.status != "draft" or proposal.kind != "operations":
        raise ProposalRejected()
    if not await readable_proposals(db, [proposal], actor):
        # As one that is not there: only who was shown it applies it.
        raise ProposalRejected()
    operations = (
        (
            await db.execute(
                select(CopilotOperation)
                .where(CopilotOperation.proposal_id == proposal.id)
                .order_by(CopilotOperation.ordinal)
            )
        )
        .scalars()
        .all()
    )
    if any(operation.operation_type in BOARD_OPERATION_TYPES for operation in operations):
        # `create_proposal` never stores one; a row that does is refused, not applied.
        proposal.status = "rejected"
        await db.flush()
        raise ProposalRejected()
    refusal = await refusal_of(db, proposal, operations, blocked=await is_blocked(db, proposal))
    if refusal is not None:
        raise ProposalRejected(refusal)
    stale = [await _is_stale(db, operation) for operation in operations]
    if not operations or any(stale):
        proposal.status = "expired"
        await db.flush()
        raise ProposalRejected()
    if not await _may_write_rules(db, list(operations), actor):
        # Not the applier's to decide: the proposal stays open for somebody
        # who may edit that agent.
        raise ProposalRejected("not_allowed")
    try:
        actor_member, _scope = await scope_for_principal(db, actor, upsert=True)
    except PermissionError:
        actor_member = None
    actor_member_id = actor_member.id if actor_member is not None else None
    db.info.pop(AWAITING_PUBLISH_KEY, None)
    try:
        # A savepoint, as the builder's apply has: a refusal half-way (a publish
        # hook refusing after its version row was written) unwinds every
        # operation, while the `rejected` status below still commits -- the
        # external MCP endpoint commits a rejected apply.
        async with db.begin_nested():
            for operation in operations:
                created = await apply_operation(
                    db,
                    tenant_id=actor.tenant_id,
                    data=operation.configuration,
                    actor_member_id=actor_member_id,
                    principal=actor,
                )
                if operation.operation_type == "agent.create" and created is not None:
                    agent = await db.get(m.Agent, created)
                    if agent is not None and agent.status == "pending_approval":
                        # The tenant's hire gate held it (`apply_operation` read
                        # the flag): raise its hire request, as the agent-create
                        # route and the builder do -- or nobody could ever
                        # approve it.
                        await create_hire_request(db, agent=agent)
    except InvalidOperation as exc:
        db.info.pop(AWAITING_PUBLISH_KEY, None)
        proposal.status = "rejected"
        await db.flush()
        rejected = ProposalRejected(exc.reason)
        if isinstance(exc.__cause__, SystemNameTaken):
            rejected.name_refusal = exc.__cause__
        raise rejected from exc
    awaiting = tuple(db.info.pop(AWAITING_PUBLISH_KEY, None) or ())
    proposal.status = "applied"
    proposal.applied_by = actor.subject
    proposal.revision += 1
    if awaiting:
        proposal.result = {
            **(proposal.result or {}),
            "awaitingPublish": [str(agent_id) for agent_id in awaiting],
        }
    await db.flush()
    await append_event(
        db,
        tenant_id=actor.tenant_id,
        actor_type="operator",
        actor_id=None,
        category="copilot",
        action="proposal.applied",
        resource={
            "proposal_id": str(proposal.id),
            "operations": [
                {
                    "label": operation.operation_type,
                    "references": operation_references(operation.configuration),
                }
                for operation in operations
            ],
        },
        principal=actor,
    )
    return ApplyResult(proposal.id, proposal.status, awaiting)
