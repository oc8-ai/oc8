""" "Immer erlauben" on the approval card, as one of the agent's rules.

Who gets what:

- A person who may edit the agent (`may_edit_agent`: the predicate
  `api.deps.authorize_agent_write` enforces) gets an ordinary, visible rule
  on the agent (`rule_from_approval`).
- Everybody else keeps today's personal standing approval
  (`approvals.allow_rules`), which answers only their own card. So does a
  core tool's card: it has no connection, so no agent rule can name it.
  Existing personal approvals stay as they are.

Only a plain hold offers it: a card the basic setting or a rule's plain
state raised (`ELIGIBLE_SOURCES`, read off `payload["guardrail"]`, which the
runtimes store from the decision's context, `card_guardrail`). Every runtime
stores it alike, with the card's `risk_tier` and `connection_id`: the
in-process engine, the isolated runtime's `/tool`, its held re-run and the
tool gateway, so the gateway's and the held re-run's plain write holds offer
it too. A card a condition, doubt, a rule not yet in effect, an admin limit
or a skill threshold raised never offers it, and neither does a call that is
not `write` tier (outward, delete, irreversible): a shortcut never makes those
run on their own.

The rule is never looser than the card's call and never lifts anything
stricter:

- scope `{connection, tool, kind: "write"}` -- that one action, only on a
  call tiered `write` as the card's was (the same tool sent outward, or
  deleting, is not what the person allowed);
- `state="auto"`, `accepted`, no `risk_acknowledged`;
- `yields_to_conditions`, so a condition on the connection or a kind still
  holds the call it matches; a `never` and the admin floor win anyway
  (`evaluate`).

It replaces only the card's own earlier rule (`card_rule_id`). Any other rule
the person set on that action is theirs: it is never overwritten, and the
card then falls back to the personal approval. A broken or not yet converted
rule set is never rewritten either.

The write is its own path, not a save (`validate.parse_for_save` refuses the
reserved origin `approval_card` on a new rule): the agent's edit right is
checked, the rule's status is written as a save writes it
(`status.upsert_statuses`, so it takes effect only once accepted and
checked), and `agent.guardrails.rule_from_approval` is audited. When the
working copy had no other unpublished change and the person may publish,
the version is published with the note "Immer erlauben" (as the owner's own
change, `owners_change_begins`); otherwise the rule waits in the working
copy, and the person's own card also gets the personal approval so they are
not asked again before the publish; the publish that puts the rule in effect
revokes that personal approval again (`retire_bridges`).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.guardrails.model import GuardrailRule, GuardrailSet, RuleScope, parse_guardrails, rule_hash

#: The verdict sources a card may come from to offer "Immer erlauben": the
#: basic setting, an action row's or a wider rule's plain state.
ELIGIBLE_SOURCES: Final = frozenset({"basic", "row", "rule"})

#: The plain holds a decision on a card can teach (the learning in
#: `oc8.learning`): the eligible sources and an own action's plain state.
#: A plain hold's card records the call's `value_eur` as its compared value
#: (`runtime.decide_connection_call`).
LEARNABLE_SOURCES: Final = ELIGIBLE_SOURCES | frozenset({"own_action"})

#: A web host (or search) the gate asks about: a core tool's per-host
#: consent, which only ever becomes the person's own standing approval.
WEB_SOURCE: Final = "web_access"

#: The only tier a card rule covers, as the card's stored `risk_tier`.
CARD_TIER: Final = "write"

ORIGIN: Final = "approval_card"
UNDERSTOOD_AS: Final = "Immer erlauben (von der Freigabe)"
PUBLISH_NOTE: Final = "Immer erlauben"
AUDIT_ACTION: Final = "agent.guardrails.rule_from_approval"
#: On a card whose rule waited in the working copy: the rule (id, hash) and
#: the personal approval given meanwhile, revoked once the rule is published
#: (`retire_bridges`).
BRIDGE_KEY: Final = "card_rule"


def card_guardrail(
    context: Mapping[str, Any], *, connection: str | None, tool: str, gate: Any = None
) -> dict[str, Any] | None:
    """What a held call's card stores as `payload["guardrail"]`: the rules'
    verdict (`runtime.decide_connection_call`'s `context["guardrail"]`) with
    the action it judged, or for the gate's own ask (`gate`, a
    `harness.pipeline.GateVerdict`) its source -- `basic` for the basic
    posture of a call no rule decides, `web_access` for a web host. None
    when nothing says why the call was held."""
    verdict = context.get("guardrail")
    if isinstance(verdict, Mapping):
        return {**verdict, "connection": connection, "tool": tool}
    if gate is None or getattr(gate, "effect", None) != "ask":
        return None
    if getattr(gate, "scope", None) is not None:
        return {"source": WEB_SOURCE}
    if not getattr(gate, "rule", ""):
        return {"source": "basic"}
    return None


def card_source(approval: m.ApprovalRequest) -> str | None:
    """The source of the hold a card is about, or None when it names none, or
    when it is another tool's (`held_as_another`)."""
    verdict = (approval.payload or {}).get("guardrail")
    if not isinstance(verdict, Mapping):
        return None
    source = verdict.get("source")
    return source if isinstance(source, str) and not held_as_another(verdict) else None


def held_as_another(verdict: Mapping[str, Any]) -> bool:
    """Whether a rule on another tool held the call (a bulk call held as the
    single calls it stands for, a delete inside a write's values): no rule on
    the call's own tool would let it run."""
    return bool(verdict.get("judged_as"))


def card_rule_id(connection: str, tool: str) -> str:
    """The rule id of the card rule on one action: stable, so a second click
    replaces the first rule instead of adding another."""
    digest = hashlib.sha1(f"{connection}|{tool}".encode(), usedforsecurity=False)
    return "card-" + digest.hexdigest()[:12]


def card_action(approval: m.ApprovalRequest) -> tuple[str, str] | None:
    """The (connection, tool) a card's rule would name, or None when the card
    cannot become an agent rule: not a held write of an agent's connection
    tool that a plain hold raised."""
    payload = approval.payload or {}
    verdict = payload.get("guardrail")
    if (
        approval.action_type != "tool_send"
        or approval.agent_id is None
        or payload.get("risk_tier") != CARD_TIER
        or not payload.get("connection_id")
        or not isinstance(verdict, Mapping)
        or verdict.get("source") not in ELIGIBLE_SOURCES
        or held_as_another(verdict)
    ):
        return None
    connection, tool = verdict.get("connection"), verdict.get("tool")
    if not (isinstance(connection, str) and connection and isinstance(tool, str) and tool):
        return None
    return connection, tool


def rule_offered(approval: m.ApprovalRequest) -> bool:
    """Whether the card can become an agent rule for someone who may edit
    the agent (`card_action`)."""
    return card_action(approval) is not None


async def cards_of_another(
    db: AsyncSession, cards: Collection[uuid.UUID], *, name: str
) -> set[uuid.UUID]:
    """Those of `cards` held on a connection that is not the one system of
    `name` now: renamed, gone, or beside another system with the name. A rule
    made from them would name whichever has it. The card keeps the id."""
    from oc8.connections.tool_connection import connection_for_context
    from oc8.data_rights.releases import shares_name

    held_on: dict[str, set[uuid.UUID]] = {}
    for card_id, payload in (
        await db.execute(
            select(m.ApprovalRequest.id, m.ApprovalRequest.payload).where(
                m.ApprovalRequest.id.in_(cards)
            )
        )
    ).tuples():
        held_on.setdefault(str((payload or {}).get("connection_id")), set()).add(card_id)
    other: set[uuid.UUID] = set()
    for connection_id, held in held_on.items():
        conn = await connection_for_context(db, connection_id)
        if conn is None or conn.name != name or await shares_name(db, conn):
            other |= held
    return other


async def may_edit_agent(
    db: AsyncSession, *, member_id: uuid.UUID, agent: m.Agent, token_role: str | None = None
) -> bool:
    """Whether the member may edit the agent's rules: `api.deps.
    agent_write_allowed`, resolved off-request from the member row (and the
    token's role, when the caller has one). Never the tenant's Assistant,
    whose rules nobody edits, nor a deleted agent."""
    from oc8.api.deps import agent_write_allowed
    from oc8.authz.authority import authority_for_member
    from oc8.authz.scope import scope_for_member
    from oc8.departments.repo import department_kind

    if agent.deleted_at is not None or agent.is_tenant_assistant:
        return False
    member = await db.get(m.OrgMember, member_id)
    if member is None or member.deleted_at is not None or member.tenant_id != agent.tenant_id:
        return False
    kind = await department_kind(db, tenant_id=agent.tenant_id, department_id=agent.department_id)
    if kind is None:
        return False
    authority = await authority_for_member(db, member, token_role=token_role)
    scope = await scope_for_member(db, member, token_role=token_role)
    return agent_write_allowed(
        kind=kind, department_id=agent.department_id, scope=scope, authority=authority
    )


@dataclass(frozen=True)
class _Plan:
    agent: m.Agent
    stored: GuardrailSet
    after: GuardrailSet
    rule: GuardrailRule


def _not_eligible(why: str) -> Exception:
    from oc8.approvals.allow_rules import NotEligible

    return NotEligible(why)


async def _plan(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    member_id: uuid.UUID,
    token_role: str | None,
    lock: bool,
) -> _Plan:
    """Everything `rule_from_approval` checks, before it writes anything;
    `lock`: hold the agent row until the transaction ends. Raises
    `NotEligible`."""
    action = card_action(approval)
    if action is None or approval.agent_id is None:
        raise _not_eligible("this card cannot become a rule")
    stmt = select(m.Agent).where(
        m.Agent.id == approval.agent_id, m.Agent.tenant_id == approval.tenant_id
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    agent = (await db.execute(stmt)).scalar_one_or_none()
    if agent is None or not await may_edit_agent(
        db, member_id=member_id, agent=agent, token_role=token_role
    ):
        raise _not_eligible("only someone who may edit the agent adds a rule to it")
    if not agent.guardrails:
        # Rules from before 0164 (`guardrails_of` derives them): writing a set
        # over them would drop what they hold.
        raise _not_eligible("the agent's rules are not converted yet")
    stored = parse_guardrails(agent.guardrails, strict=False)
    if stored.broken:
        # Rewriting a broken set would persist what lenient parsing dropped.
        raise _not_eligible("the agent's rules could not be read")
    connection, tool = action
    if await cards_of_another(db, {approval.id}, name=connection):
        raise _not_eligible("the card's system is not the only one with its name")
    rule = GuardrailRule(
        id=card_rule_id(connection, tool),
        scope=RuleScope(connection=connection, tool=tool, kind=CARD_TIER),
        state="auto",
        accepted=True,
        origin=ORIGIN,
        yields_to_conditions=True,
        understood_as=UNDERSTOOD_AS,
    )
    for other in stored.rules:
        if other.id != rule.id and (other.scope.connection, other.scope.tool) == action:
            raise _not_eligible("the agent already has a rule on this action")
    await _check(db, agent, rule)
    after = stored.model_copy(
        update={"rules": [r for r in stored.rules if r.id != rule.id] + [rule]}
    )
    return _Plan(agent=agent, stored=stored, after=after, rule=rule)


async def _check(db: AsyncSession, agent: m.Agent, rule: GuardrailRule) -> None:
    """The card rule against the agent, as a save checks a rule
    (`validate.check_against`): an assigned connection, a tool its catalog
    knows. Raises `NotEligible`."""
    from oc8.guardrails.catalog import action_catalog
    from oc8.guardrails.runtime import assigned_policies
    from oc8.guardrails.validate import RuleRefused, check_against

    dept = await db.get(m.Department, agent.department_id)
    frame = dict(dept.frame or {}) if dept is not None else {}
    narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
    assigned = {k for k, p in assigned_policies(frame, narrowing).items() if p.enabled}
    connection = rule.scope.connection or ""
    catalog = (
        await action_catalog(db, tenant_id=agent.tenant_id, connections=[connection])
        if connection in assigned
        else []
    )
    try:
        check_against(GuardrailSet(rules=[rule]), assigned=assigned, catalog=catalog, locked={})
    except RuleRefused as exc:
        raise _not_eligible(f"the rule does not fit the agent ({exc.code})") from exc


async def card_rule_possible(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    member_id: uuid.UUID,
    token_role: str | None = None,
) -> bool:
    """Whether `rule_from_approval` would add the rule once the member
    approved the card: asked before the decision, so a refusal leaves no
    decision behind, and for the card's offer (`always_allow_as_rule`).
    Writes and locks nothing."""
    from oc8.approvals.allow_rules import NotEligible

    try:
        await _plan(db, approval=approval, member_id=member_id, token_role=token_role, lock=False)
    except NotEligible:
        return False
    return True


async def rule_from_approval(
    db: AsyncSession,
    *,
    approval: m.ApprovalRequest,
    member_id: uuid.UUID,
    token_role: str | None = None,
    may_publish: bool = False,
) -> GuardrailRule:
    """Add (or replace) the card's rule on its agent, in the caller's
    transaction; see the module docstring. `member_id` approved the card;
    `may_publish`: they hold `agent_version:publish` for the agent's
    department. Raises `NotEligible` (nothing written)."""
    from oc8.agents.versioning import draft_status
    from oc8.approvals.allow_rules import create_rule_from_approval, rule_eligible
    from oc8.audit import append_event
    from oc8.guardrails.catalog import action_catalog
    from oc8.guardrails.legacy import guardrails_json
    from oc8.guardrails.status import schedule_refresh, upsert_statuses

    if approval.status != "approved" or approval.decided_by != member_id:
        raise _not_eligible("the rule comes only from your own approval of the card")
    plan = await _plan(db, approval=approval, member_id=member_id, token_role=token_role, lock=True)
    agent, rule = plan.agent, plan.rule
    # Read now: a refused publish rolls its savepoint back and expires the row.
    agent_id, tenant_id = agent.id, agent.tenant_id
    clean = not (await draft_status(db, agent)).dirty
    agent.guardrails = guardrails_json(plan.after)
    catalog = await action_catalog(
        db, tenant_id=agent.tenant_id, connections=[rule.scope.connection or ""]
    )
    await upsert_statuses(db, agent=agent, gs=plan.after, catalog=catalog, member_id=member_id)
    published = (
        clean
        and may_publish
        and await publish_owners_change(db, agent, member_id, note=PUBLISH_NOTE)
    )
    if not published and rule_eligible(approval):
        # Not asked again on their own card until the rule is published;
        # that publish revokes it again (`retire_bridges`).
        bridge = await create_rule_from_approval(db, approval=approval, member_id=member_id)
        approval.payload = {
            **(approval.payload or {}),
            BRIDGE_KEY: {
                "rule_id": rule.id,
                "rule_hash": rule_hash(rule),
                "allow_rule_id": str(bridge.id),
            },
        }
        await db.flush()
    member = await db.get(m.OrgMember, member_id)
    await append_event(
        db,
        tenant_id=tenant_id,
        actor_type="operator",
        actor_id=member_id,
        category="authz",
        action=AUDIT_ACTION,
        resource={
            "agent_id": str(agent_id),
            "approval_id": str(approval.id),
            "rule_id": rule.id,
            "rule_hash": rule_hash(rule),
            "connection": rule.scope.connection,
            "tool": rule.scope.tool,
            "replaced": any(r.id == rule.id for r in plan.stored.rules),
            "published": published,
            "by": member.subject if member is not None else None,
        },
    )
    schedule_refresh(tenant_id, agent_id, db=db)
    return rule


async def publish_owners_change(
    db: AsyncSession, agent: m.Agent, member_id: uuid.UUID, *, note: str
) -> bool:
    """Publish the working copy with `note` as the member's own change
    (`owners_change_begins`), in a SAVEPOINT; False when the publish does not
    go through (a hire awaiting approval, nothing to publish, a publish hook
    refusing), which leaves the change in the working copy. A refused publish
    rolls its SAVEPOINT back and expires the session's rows: read what you
    need of `agent` before."""
    from oc8.agents.publish_hooks import PublishHookFailed
    from oc8.agents.versioning import AwaitingHireApproval, NoChangesToPublish, publish_version
    from oc8.departments.owner_confirmation import (
        CORE,
        RULES,
        TOOLS,
        owners_change_begins,
        owners_change_done,
    )

    try:
        async with db.begin_nested():
            change = await owners_change_begins(
                db, agent.department_id, member_id, touches=frozenset({CORE, TOOLS, RULES})
            )
            await publish_version(db, agent, origin="person", note=note, published_by=member_id)
            await owners_change_done(db, change)
    except (AwaitingHireApproval, NoChangesToPublish, PublishHookFailed):
        return False
    return True


async def retire_bridges(db: AsyncSession, agent: m.Agent, payload: Mapping[str, Any]) -> None:
    """Called at every publish (`agents.versioning.publish_version`): revoke
    the personal approvals a card rule's wait in the working copy gave
    (`BRIDGE_KEY` on the card) once `payload`, the version just published,
    puts exactly that rule in effect -- accepted and checked for its hash.
    Deleting the visible rule later then really ends the shortcut."""
    from oc8.approvals.allow_rules import revoke_rule
    from oc8.approvals.repo import card_rule_bridges
    from oc8.guardrails.status import stored_statuses

    stored = payload.get("guardrails")
    if not stored:
        return
    gs = parse_guardrails(stored, strict=False)
    statuses = await stored_statuses(db, agent_id=agent.id)
    live = {
        (r.id, rule_hash(r))
        for r in gs.rules
        if r.accepted
        and (row := statuses.get((r.id, rule_hash(r)))) is not None
        and row.check == "checkable"
    }
    if not live:
        return
    for card in await card_rule_bridges(db, agent_id=agent.id):
        marker = (card.payload or {}).get(BRIDGE_KEY)
        if not isinstance(marker, Mapping):
            continue
        if (marker.get("rule_id"), marker.get("rule_hash")) not in live:
            continue
        try:
            allow_id = uuid.UUID(str(marker.get("allow_rule_id")))
        except ValueError:
            allow_id = None
        allow = await db.get(m.ToolAllowRule, allow_id) if allow_id is not None else None
        if allow is not None and allow.revoked_at is None:
            await revoke_rule(db, rule_id=allow.id, member_id=allow.member_id)
        card.payload = {k: v for k, v in (card.payload or {}).items() if k != BRIDGE_KEY}
    await db.flush()


async def rule_published(db: AsyncSession, agent_id: uuid.UUID, rule: GuardrailRule) -> bool:
    """Whether the agent's published version holds exactly this rule."""
    from oc8.agents.versioning import version_payload

    version_id = (
        await db.execute(select(m.Agent.current_version_id).where(m.Agent.id == agent_id))
    ).scalar_one_or_none()
    if version_id is None:
        return False
    version = await db.get(m.AgentVersion, version_id)
    if version is None:
        return False
    live = parse_guardrails(version_payload(version).get("guardrails") or None, strict=False)
    digest = rule_hash(rule)
    return any(r.id == rule.id and rule_hash(r) == digest for r in live.rules)
