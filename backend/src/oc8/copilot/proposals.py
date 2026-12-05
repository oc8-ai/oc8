"""Proposal creation and single-use application."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.hire import create_hire_request
from oc8.audit import append_event
from oc8.auth import Principal
from oc8.authz.scope import scope_for_principal
from oc8.copilot.capabilities import (
    AWAITING_PUBLISH_KEY,
    BOARD_OPERATION_TYPES,
    InvalidOperation,
    apply_operation,
    operation_data,
    operation_label,
    operation_references,
    parse_operations,
    target_revision,
)
from oc8.copilot.models import CopilotOperation, CopilotProposal


class ProposalRejected(ValueError):
    """`reason`: why, when an operation said (`InvalidOperation.reason`: a
    fixed code or a publish hook's refusal -- never submitted text)."""

    def __init__(self, reason: str | None = None) -> None:
        message = "copilot proposal cannot be applied"
        super().__init__(f"{message}: {reason}" if reason else message)
        self.reason = reason


class ProposalNotRejectable(ValueError):
    def __init__(self) -> None:
        super().__init__("copilot proposal cannot be rejected")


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
) -> CopilotProposal:
    parsed = parse_operations(operations)
    if any(operation.type in BOARD_OPERATION_TYPES for operation in parsed):
        # Boards reach a tenant only through builder proposals, which apply the
        # department rule (apply, or ask for approval); this path has none.
        raise InvalidOperation("board_builder_only")
    proposal = CopilotProposal(tenant_id=actor.tenant_id, created_by=actor.subject,
                               idempotency_key=idempotency_key or uuid.uuid4())
    db.add(proposal)
    await db.flush()
    for ordinal, operation in enumerate(parsed):
        db.add(CopilotOperation(tenant_id=actor.tenant_id, proposal_id=proposal.id, ordinal=ordinal,
                                 operation_type=operation_label(operation.type),
                                 configuration=operation_data(operation),
                                 target_revision=await target_revision(db, operation)))
    await db.flush()
    # From the actor, not hardcoded: an agent (the tenant Assistant) can create a
    # proposal now, and an audit line that calls that an operator is simply
    # false. `Principal.kind` is the same vocabulary actor_type already uses.
    await append_event(db, tenant_id=actor.tenant_id, actor_type=actor.kind, actor_id=None,
                       category="copilot", action="proposal.created",
                       resource={"proposal_id": str(proposal.id), "operation_count": len(parsed)},
                       principal=actor)
    return proposal


async def _is_stale(db: AsyncSession, operation: CopilotOperation) -> bool:
    parsed = parse_operations([operation.configuration])[0]
    try:
        return operation.target_revision != await target_revision(db, parsed, lock_for_apply=True)
    except InvalidOperation:
        return True


async def reject_proposal(
    db: AsyncSession, proposal_id: uuid.UUID, actor: Principal
) -> CopilotProposal:
    """Reject a draft without calling any capability applier."""
    proposal = await db.get(CopilotProposal, proposal_id)
    if proposal is None or proposal.status != "draft" or proposal.kind != "operations":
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
    operations = (await db.execute(select(CopilotOperation).where(
        CopilotOperation.proposal_id == proposal.id).order_by(CopilotOperation.ordinal)
    )).scalars().all()
    if any(operation.operation_type in BOARD_OPERATION_TYPES for operation in operations):
        # `create_proposal` never stores one; a row that does is refused, not applied.
        proposal.status = "rejected"
        await db.flush()
        raise ProposalRejected()
    stale = [await _is_stale(db, operation) for operation in operations]
    if not operations or any(stale):
        proposal.status = "expired"
        await db.flush()
        raise ProposalRejected()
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
        raise ProposalRejected(exc.reason) from exc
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
    await append_event(db, tenant_id=actor.tenant_id, actor_type="operator", actor_id=None,
                       category="copilot", action="proposal.applied",
                       resource={
                           "proposal_id": str(proposal.id),
                           "operations": [
                               {
                                   "label": operation.operation_type,
                                   "references": operation_references(operation.configuration),
                               }
                               for operation in operations
                           ],
                       }, principal=actor)
    return ApplyResult(proposal.id, proposal.status, awaiting)
