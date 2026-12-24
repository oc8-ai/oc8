"""Rule suggestions from approvals over HTTP: an agent's open ones, accept
and decline (`learning.rule_suggestions`, `guardrails.learned_rule`), and
the suggestion an approval card reached (`suggestion_offers`, for
`GET /approvals`).

Who: only whoever may edit the agent (`require_agent_write`, then
`authorize_agent_write` for its department through
`agent_guardrails._editable_agent`) sees, accepts or declines one; everyone
else gets 404, as on every other write of the agent. A personal
department's agent follows `authorize_agent_write` too. The approvals inbox
carries a card's suggestion (`ApprovalDTO.rule_suggestion`) for those
callers only: someone who may approve a card but not edit its agent sees
none.

Whoever may not see the content of every run behind an "up to" or "domains"
suggestion is not told of it: its bound and domains are what those runs read
(`rule_suggestions.visible_to`). It is not listed, no card carries it, and
accept and decline answer as for one that does not exist (`not_open`).

Learning switched off (the agent's or the tenant's switch): nothing is
listed, no card carries one, accept and decline answer 409 `learning_off`.
The rows are hidden, not superseded.

What a suggestion shows (`RuleSuggestionDTO`, D1): the proposal (pattern,
bound, compared field, a raise's old bound), the counts, and the highest
approved / lowest rejected compared value -- no other record data. A
"domains" one adds its recipient domains, those the learned rule already
holds, each new domain's approval count, and whether the tool sends
irreversibly (`irreversible_send`: the accept then needs
`acknowledgeIrreversible` instead of the outward tick) -- domains and counts
only, never an address. Who
approved (ruling G6): an approver is named when the viewer holds
`member:view` tenant-wide or the approver belongs to the agent's department
(`departments.repo.departments_of_members`, read once per request;
standard departments only, so a personal agent's department names nobody);
the viewer's own approvals are always `you`; everyone else is summed into
`others`. No member id is ever sent. Bounds and values are exact decimals,
sent as JSON numbers.

Errors: `SuggestionRefused` -> 409 `{"code": ...}` (`not_open`, `stale`,
`rule_exists`, `learning_off`, `not_converted`, `unreadable`) or 422
(`outward_not_acknowledged`, `bound_not_allowed`, `bound_invalid`,
`domains_not_allowed`, `domains_invalid`, `irreversible_not_acknowledged`);
`RuleRefused` -> `agents_write.refuse_rule`; `NotEligible` -> 404. A `stale`
accept superseded its row: the route commits that before answering, since
the request session rolls back on an error. Accept and decline announce the
change live (`rule_suggestions.EVENT`, ids only), published or not.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Final, cast

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.api.deps import DbSession, require_agent_write
from oc8.api.v1._always_allow import may_publish_agent, writable_agents
from oc8.api.v1.agent_guardrails import _editable_agent
from oc8.api.v1.agents_write import refuse_rule
from oc8.approvals.allow_rules import NotEligible
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import MEMBER, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.departments.repo import departments_of_members
from oc8.guardrails.catalog import ConnectionActions
from oc8.guardrails.learned_rule import (
    SuggestionRefused,
    accept_suggestion,
    decline_suggestion,
)
from oc8.guardrails.model import FieldRef, parse_guardrails
from oc8.guardrails.status import agent_catalog
from oc8.guardrails.validate import RuleRefused
from oc8.learning.calls import learning_switched_on
from oc8.learning.rule_signals import card_key
from oc8.learning.rule_suggestions import (
    announce_live,
    open_suggestions,
    suggestion_key,
    visible_to,
)
from oc8.schemas.dto import DomainCountDTO, RuleSuggestionDTO, SuggestionApproverDTO
from oc8.schemas.requests import AcceptRuleSuggestionRequest

router = APIRouter()

#: The refusals that are the person's input (422); every other one is the
#: suggestion's or the agent's state (409).
_INPUT_REFUSALS: Final = frozenset(
    {
        "outward_not_acknowledged",
        "bound_not_allowed",
        "bound_invalid",
        "domains_not_allowed",
        "domains_invalid",
        "irreversible_not_acknowledged",
    }
)
#: The one compared value shown as money.
_VALUE_EUR: Final = {"source": "capa", "key": "value_eur"}


def _number(value: Any) -> Decimal | None:
    """A stored bound or value (a plain decimal string or a Decimal), exact."""
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _field_label(
    field: Mapping[str, Any] | None, connection: ConnectionActions | None, tool: str
) -> str | None:
    """The compared field as the action catalog names it, else its key or
    path."""
    if not field:
        return None
    try:
        ref = FieldRef.model_validate(field)
    except ValueError:
        return None
    if connection is not None:
        options = [
            *(o for a in connection.actions if a.tool == tool for o in a.fields),
            *connection.connection_fields,
        ]
        for option in options:
            if option.ref == ref:
                return option.label
    if ref.check_path is not None:
        return ref.check_path.field or None
    return ref.key or ref.path


def _domains(value: Any) -> list[str]:
    """A stored domain list: its strings, sorted."""
    return sorted(d for d in value if isinstance(d, str)) if isinstance(value, list) else []


def _domain_counts(evidence: Mapping[str, Any]) -> list[DomainCountDTO]:
    """The new domains' approval counts (`Evidence.domains`), by domain."""
    raw = evidence.get("domains")
    out: list[DomainCountDTO] = []
    for domain, n in raw.items() if isinstance(raw, Mapping) else ():
        if isinstance(domain, str) and isinstance(n, int) and not isinstance(n, bool):
            out.append(DomainCountDTO(domain=domain, approved=n))
    return sorted(out, key=lambda c: c.domain)


def _counts(row: m.RuleSuggestion) -> dict[uuid.UUID, int]:
    """Who approved how often, from the row's evidence (member id -> n)."""
    evidence = row.evidence if isinstance(row.evidence, Mapping) else {}
    raw = evidence.get("approvers")
    counts: dict[uuid.UUID, int] = {}
    for key, n in raw.items() if isinstance(raw, Mapping) else ():
        try:
            member_id = uuid.UUID(str(key))
            counts[member_id] = counts.get(member_id, 0) + int(n)
        except (TypeError, ValueError):
            continue
    return counts


@dataclass(frozen=True)
class Approvers:
    """The counted approvers of a request's suggestions: their member rows
    and the departments they belong to, each read once (`approvers_of`)."""

    members: Mapping[uuid.UUID, m.OrgMember]
    belongs: Mapping[uuid.UUID, frozenset[uuid.UUID]]


async def approvers_of(
    db: AsyncSession, *, tenant_id: uuid.UUID, rows: Sequence[m.RuleSuggestion]
) -> Approvers:
    """Everyone counted on `rows`, in two reads: their member rows and their
    departments (`departments_of_members`)."""
    ids = {member_id for row in rows for member_id in _counts(row)}
    if not ids:
        return Approvers(members={}, belongs={})
    members = {
        member.id: member
        for member in (
            await db.execute(
                select(m.OrgMember).where(
                    m.OrgMember.id.in_(ids), m.OrgMember.tenant_id == tenant_id
                )
            )
        ).scalars()
    }
    belongs = await departments_of_members(db, tenant_id=tenant_id, member_ids=list(members))
    return Approvers(members=members, belongs=belongs)


def _approvers(
    row: m.RuleSuggestion,
    people: Approvers,
    *,
    agent: m.Agent,
    viewer_id: uuid.UUID,
    tenant_wide_names: bool,
) -> tuple[list[SuggestionApproverDTO], int]:
    """Who approved, as the viewer may see them (ruling G6), and the count
    of everyone else."""
    others = 0
    out: list[SuggestionApproverDTO] = []
    for member_id, n in _counts(row).items():
        member = people.members.get(member_id)
        name: str | None = None
        if member is not None and (
            tenant_wide_names or agent.department_id in people.belongs.get(member_id, ())
        ):
            name = member.display_name or member.email or None
        if member_id == viewer_id:
            out.append(SuggestionApproverDTO(name=name, you=True, count=n))
        elif name is not None:
            out.append(SuggestionApproverDTO(name=name, you=False, count=n))
        else:
            others += n
    out.sort(key=lambda a: (-a.count, not a.you, a.name or ""))
    return out, others


async def suggestion_dto(
    db: AsyncSession,
    row: m.RuleSuggestion,
    *,
    agent: m.Agent,
    viewer_id: uuid.UUID,
    tenant_wide_names: bool,
    catalog: Sequence[ConnectionActions] | None = None,
    people: Approvers | None = None,
) -> RuleSuggestionDTO:
    """The suggestion as `viewer_id` sees it (module docstring). Labels come
    from the agent's action catalog, the own action's from the working copy.
    A caller with many rows reads `catalog` and `people` (`approvers_of`)
    once per request and passes them in."""
    if catalog is None:
        catalog = await agent_catalog(db, agent)
    if people is None:
        people = await approvers_of(db, tenant_id=agent.tenant_id, rows=[row])
    key = suggestion_key(row)
    connection = next((c for c in catalog if c.connection == key.connection), None)
    action = (
        next((a for a in connection.actions if a.tool == key.tool), None) if connection else None
    )
    own_label: str | None = None
    if key.own_action is not None:
        working = parse_guardrails(agent.guardrails or None, strict=False)
        own_label = next((a.label for a in working.own_actions if a.id == key.own_action), None)
    proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
    evidence = row.evidence if isinstance(row.evidence, Mapping) else {}
    field = proposal.get("field") if isinstance(proposal.get("field"), Mapping) else None
    target = proposal.get("target") if isinstance(proposal.get("target"), Mapping) else None
    approvers, others = _approvers(
        row,
        people,
        agent=agent,
        viewer_id=viewer_id,
        tenant_wide_names=tenant_wide_names,
    )
    return RuleSuggestionDTO(
        id=str(row.id),
        agent_id=str(row.agent_id),
        connection=key.connection,
        connection_label=connection.label if connection else key.connection,
        tool=key.tool,
        tool_label=action.label if action else key.tool,
        own_action=key.own_action,
        own_action_label=own_label,
        tier=key.tier,
        pattern=cast(Any, row.pattern),
        change="raise_bound" if target is not None else "new_rule",
        bound=_number(row.bound),
        old_bound=_number(target.get("old_bound")) if target is not None else None,
        value_kind="eur" if field is not None and dict(field) == _VALUE_EUR else "number",
        field_label=_field_label(field, connection, key.tool),
        approved=int(evidence.get("approved") or 0),
        rejected=int(evidence.get("rejected") or 0),
        highest_approved=_number(evidence.get("highest_approved")),
        lowest_rejected=_number(evidence.get("lowest_rejected")),
        approvers=approvers,
        others=others,
        domains=_domains(proposal.get("domains")),
        accepted_domains=_domains(proposal.get("accepted")),
        domain_counts=_domain_counts(evidence),
        irreversible_send=proposal.get("irreversible_send") is True,
        state=cast(Any, row.state),
        rule_id=row.rule_id,
        published=row.published,
        created_at=row.created_at,
    )


async def _tenant_wide_names(request: Request, db: AsyncSession, actor: HumanActor) -> bool:
    authority = await authority_for_principal(request, db, actor.principal)
    return perm(MEMBER, VIEW) in authority.tenant_wide


async def suggestion_offers(
    request: Request,
    db: AsyncSession,
    actor: HumanActor,
    rows: Sequence[m.ApprovalRequest],
) -> dict[uuid.UUID, RuleSuggestionDTO]:
    """The open suggestion each card among `rows` reached (pending or
    decided: its `card_key`), for the cards whose agent `actor` may edit and
    learns (`ApprovalDTO.rule_suggestion`)."""
    keyed = [(a, k) for a in rows if (k := card_key(a)) is not None]
    writable = await writable_agents(request, db, actor, {k.agent_id for _a, k in keyed})
    if not writable:
        return {}
    agents: dict[uuid.UUID, m.Agent] = {}
    for agent_id in writable:
        agent = await db.get(m.Agent, agent_id)
        if (
            agent is not None
            and agent.deleted_at is None
            and not agent.is_tenant_assistant
            and await learning_switched_on(db, agent=agent, tenant_id=agent.tenant_id)
        ):
            agents[agent_id] = agent
    if not agents:
        return {}
    reached = {key for _a, key in keyed}
    found = await db.scalars(
        select(m.RuleSuggestion).where(
            m.RuleSuggestion.agent_id.in_(agents), m.RuleSuggestion.state == "open"
        )
    )
    rows_reached = [s for s in found if suggestion_key(s) in reached]
    suggestions = {
        suggestion_key(s): s for s in await visible_to(db, rows_reached, member_id=actor.member.id)
    }
    if not suggestions:
        return {}
    names = await _tenant_wide_names(request, db, actor)
    people = await approvers_of(
        db, tenant_id=actor.principal.tenant_id, rows=list(suggestions.values())
    )
    catalogs: dict[uuid.UUID, Sequence[ConnectionActions]] = {}
    dtos: dict[uuid.UUID, RuleSuggestionDTO] = {}
    out: dict[uuid.UUID, RuleSuggestionDTO] = {}
    for approval, key in keyed:
        agent = agents.get(key.agent_id)
        row = suggestions.get(key)
        if agent is None or row is None:
            continue
        if row.id not in dtos:
            if agent.id not in catalogs:
                catalogs[agent.id] = await agent_catalog(db, agent)
            dtos[row.id] = await suggestion_dto(
                db,
                row,
                agent=agent,
                viewer_id=actor.member.id,
                tenant_wide_names=names,
                catalog=catalogs[agent.id],
                people=people,
            )
        out[approval.id] = dtos[row.id]
    return out


def _refused(exc: SuggestionRefused) -> HTTPException:
    code = (
        status.HTTP_422_UNPROCESSABLE_CONTENT
        if exc.code in _INPUT_REFUSALS
        else status.HTTP_409_CONFLICT
    )
    return HTTPException(code, {"code": exc.code})


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")


async def _decided(db: AsyncSession, suggestion_id: uuid.UUID) -> m.RuleSuggestion:
    """The row as the decision left it: `published` is written by the
    publish hook behind the session's back."""
    row = (
        await db.execute(
            select(m.RuleSuggestion)
            .where(m.RuleSuggestion.id == suggestion_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return row


@router.get("/agents/{agent_id}/rule-suggestions", response_model=list[RuleSuggestionDTO])
async def list_rule_suggestions(
    agent_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> list[RuleSuggestionDTO]:
    """The agent's open suggestions, oldest first; `[]` while learning is
    switched off. 404 for an agent the caller cannot edit."""
    agent = await _editable_agent(db, request, actor, agent_id)
    rows = await visible_to(db, await open_suggestions(db, agent=agent), member_id=actor.member.id)
    if not rows:
        return []
    names = await _tenant_wide_names(request, db, actor)
    catalog = await agent_catalog(db, agent)
    people = await approvers_of(db, tenant_id=agent.tenant_id, rows=rows)
    return [
        await suggestion_dto(
            db,
            row,
            agent=agent,
            viewer_id=actor.member.id,
            tenant_wide_names=names,
            catalog=catalog,
            people=people,
        )
        for row in rows
    ]


@router.post(
    "/agents/{agent_id}/rule-suggestions/{suggestion_id}/accept",
    response_model=RuleSuggestionDTO,
)
async def accept_rule_suggestion(
    agent_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    body: AcceptRuleSuggestionRequest,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> RuleSuggestionDTO:
    """Accept the suggestion (`learned_rule.accept_suggestion`): published
    when the working copy had no other change and the caller may publish
    (`agent_version:publish` for the agent's department), else waiting in
    the working copy (`published` false). `domains` keeps a subset of a
    "domains" proposal; `acknowledgeIrreversible` is required, and checked
    by the server, only on a tool that sends irreversibly."""
    agent = await _editable_agent(db, request, actor, agent_id)
    may_publish = await may_publish_agent(request, db, actor, agent)
    try:
        await accept_suggestion(
            db,
            suggestion_id=suggestion_id,
            agent=agent,
            member_id=actor.member.id,
            token_role=actor.principal.role or None,
            may_publish=may_publish,
            bound=body.bound,
            outward_acknowledged=body.acknowledge_outward,
            domains=body.domains,
            irreversible_acknowledged=body.acknowledge_irreversible,
        )
    except SuggestionRefused as exc:
        if exc.code == "stale":
            # The supersede is the one write a refusal keeps.
            announce_live(db, agent)
            await db.commit()
        raise _refused(exc) from None
    except RuleRefused as exc:
        raise refuse_rule(exc) from None
    except NotEligible:
        raise _not_found() from None
    announce_live(db, agent)
    # A refused publish expires the session's rows.
    await db.refresh(agent)
    row = await _decided(db, suggestion_id)
    return await suggestion_dto(
        db,
        row,
        agent=agent,
        viewer_id=actor.member.id,
        tenant_wide_names=await _tenant_wide_names(request, db, actor),
    )


@router.post(
    "/agents/{agent_id}/rule-suggestions/{suggestion_id}/decline",
    response_model=RuleSuggestionDTO,
)
async def decline_rule_suggestion(
    agent_id: uuid.UUID,
    suggestion_id: uuid.UUID,
    db: DbSession,
    request: Request,
    actor: Annotated[HumanActor, Depends(require_agent_write())],
) -> RuleSuggestionDTO:
    """Decline the suggestion (`learned_rule.decline_suggestion`): it is not
    offered again (an "up to" only at a bound at least a factor of 2 away)."""
    agent = await _editable_agent(db, request, actor, agent_id)
    try:
        await decline_suggestion(
            db,
            suggestion_id=suggestion_id,
            agent=agent,
            member_id=actor.member.id,
            token_role=actor.principal.role or None,
        )
    except SuggestionRefused as exc:
        raise _refused(exc) from None
    except NotEligible:
        raise _not_found() from None
    announce_live(db, agent)
    # A refused publish expires the session's rows.
    await db.refresh(agent)
    row = await _decided(db, suggestion_id)
    return await suggestion_dto(
        db,
        row,
        agent=agent,
        viewer_id=actor.member.id,
        tenant_wide_names=await _tenant_wide_names(request, db, actor),
    )
