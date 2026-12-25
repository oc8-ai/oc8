"""Decisions on an agent's held calls, as signals for rule suggestions.

One `agent_rule_signal` row per decision on a held call's card: the action
(an `ActionKey`), approved or rejected, by whom and when, the kind of hold
(`plain` or `condition`), and the ONE value the call was compared on
(`payload["guardrail"]["compared"]`), and the recipients' domains (owner
decision D1, `recipients_of`), never an address -- never another argument or
record value (D1). The pattern code (`learning.rule_patterns`) reads these rows;
nothing here suggests or applies anything.

When: after the decision commits, in the background, on a session of its own
(`schedule_rule_signal` -> `record_rule_signal`), never in the decision's
transaction or a SAVEPOINT of it. A rolled-back decision records nothing, and
a failure here is logged, never raised into the decision.

What is NOT a signal (spec "What is not a signal"), and why:

- a decision a personal "Immer erlauben" rule made (`via == allow_rules.
  VIA`): nobody looked at that call, so it says nothing new;
- a decision the Copilot made for a person (`via == "copilot"`, `AgentActor`):
  the model must not manufacture evidence for loosening rules;
- the person's stage of a call a department decides afterwards
  (`department_after_person`): only the final stage counts, and once -- a
  department stage counts under the person's card (`member_approval_id`,
  the root card), so the unique `approval_id` dedupes it (ruling G5);
- expired cards, flow approvals, decisions, budget incidents and every other
  card that is not a held call (`tool_send`): no person judged the agent's
  call on them;
- core tools without a connection (no `connection_id`): no agent rule can
  name them;
- the read, delete and irreversible tiers (`LEARNED_TIERS` only): a
  suggestion never makes deleting or irreversible actions run on their own;
- holds a suggestion must not route around: doubt, a strict basic setting's
  hold, an admin limit, a skill threshold, the risk floor, a broken rule set,
  a web host's ask -- only plain holds (`LEARNABLE_SOURCES`) and a condition
  count;
- a call of a tool that deletes or cannot be undone, at whatever tier the
  call was (`catalog.tool_harm`: the config's destructive or irreversible
  tools, or a `destructiveHint`; checked apart from the tier ranking, where
  outward hides it), or that the runtimes can also tier so
  (`catalog.tool_tiers` holds a tier of `NO_SUGGESTION_TIERS`): no
  suggestion is ever made on it, and the suggestion path must refuse it too.
  One exception (decision 4): a tool that cannot be undone because it sends
  (`"irreversible_send"`: named in both `irreversible_tools` and
  `outward_tools`, and not deleting) is recorded, for pattern 3 (`domains`)
  only; the refresh keeps patterns 1 and 2 off it. The gate is the most
  permissive one, `catalog.refuses_suggestion(..., pattern="domains")`, so a
  tool no pattern is open to records nothing;
- an outward call while `catalog.tool_tiers` is empty (the listing is cold or
  does not hold the tool): outward ranks above destructive, so only a warm
  listing shows whether the tool deletes (`catalog.tiers_refuse_suggestion`);
- a call that is more than one own action at once: which one was approved?
- rehearsals and temporary chats (`outcomes.teaches`): nothing is learnt
  from them;
- the tenant's Assistant, a deleted agent, or learning switched off for the
  agent or the tenant (`learning_switched_on`);
- a card held under older rules: the marker of the run's pinned version must
  equal the published one (`action_marker`), so a publish that changed the
  action starts the count afresh. No pinned or published version: no signal
  (fail closed).

A condition hold counts as a decision, but keeps its rule and value only when
the condition is the person's own bound on that value a suggestion may raise
(`raise_targets`, decision 5); a wider rule's condition, or one on another
field, counts without them. Only a positive, finite value is kept (an
approval at 0 is no evidence for an upper bound). On a card whose message the
person edited before approving (`edited_arguments`), the value is kept only
for an argument no edit may change (`approval_resume.EDITABLE_KEYS`): a capa's
or a record's value may have moved with the edit (ruling G7).

The recipients' domains are the card's term (`guardrail["recipients"]`,
written only for a tool whose capa declares its recipient fields):
`{"domains": [...]}` when every recipient was read clear, `{"unclear": true}`
when not -- or when the term is malformed (fail closed) -- and NULL when the
card has none (an undeclared tool: no domain signal). The term is kept on
every signal; which ones count (approvals of plain holds only; an unclear
approval counts towards no domain, an unclear rejection blocks pattern 3) is
the pattern's business (`learning.rule_patterns`).

A newly recorded signal refreshes the action's suggestion in the same job,
in a SAVEPOINT (`rule_suggestions.refresh_suggestion`): a failure there is
logged and keeps the signal.

Signals older than `SIGNAL_RETENTION` are pruned daily (`prune_rule_signals`,
from `learning.archive`), on the same inclusive boundary the patterns count.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final, cast

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals import repo
from oc8.approvals.allow_rules import VIA as ALWAYS_ALLOW
from oc8.db.session import tenant_session
from oc8.guardrails.card_rule import LEARNABLE_SOURCES, cards_of_another, held_as_another
from oc8.guardrails.catalog import (
    admin_frame_of,
    admin_rule_ids,
    refuses_suggestion,
    tool_harm,
    tool_tiers,
)
from oc8.guardrails.learned_rule import (
    LEARNED_TIERS,
    ActionKey,
    LearnedTier,
    action_marker,
    raise_targets,
)
from oc8.guardrails.model import GuardrailSet, parse_guardrails
from oc8.guardrails.recipients import canonical_domain
from oc8.learning import background
from oc8.learning.rule_patterns import SIGNAL_RETENTION, Signal

logger = logging.getLogger(__name__)

#: The hold sources a decision can teach: plain holds and a condition.
SIGNAL_SOURCES: Final = LEARNABLE_SOURCES | frozenset({"condition"})
#: The doors whose decisions are no signal (module docstring): an "Immer
#: erlauben" rule, and the Copilot (`authz.scope.AgentActor`).
NOT_SIGNAL_VIAS: Final = frozenset({ALWAYS_ALLOW, "copilot"})
_PATH_ROOT: Final = re.compile(r"[.\[]")


def card_key(approval: m.ApprovalRequest) -> ActionKey | None:
    """The action a held call's card is about, or None when no decision on
    it may teach a suggestion (module docstring). Reads the card only, so it
    works on a pending card too."""
    payload = approval.payload or {}
    verdict = payload.get("guardrail")
    tier = payload.get("risk_tier")
    if (
        approval.action_type != "tool_send"
        or approval.agent_id is None
        or tier not in LEARNED_TIERS
        or not payload.get("connection_id")
        or not isinstance(verdict, Mapping)
        or verdict.get("state") != "approval"
        or verdict.get("source") not in SIGNAL_SOURCES
        or held_as_another(verdict)
    ):
        return None
    connection, tool = verdict.get("connection"), verdict.get("tool")
    if not (isinstance(connection, str) and connection and isinstance(tool, str) and tool):
        return None
    own = verdict.get("own_actions") or []
    if not isinstance(own, list) or len(own) > 1 or not all(isinstance(a, str) for a in own):
        return None
    return ActionKey(
        agent_id=approval.agent_id,
        connection=connection,
        tool=tool,
        own_action=own[0] if own else None,
        tier=cast(LearnedTier, tier),
    )


def _positive(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    out = Decimal(value) if isinstance(value, int) else Decimal(repr(value))
    return out if out.is_finite() and out > 0 else None


def _untouched_by_edit(field: Mapping[str, Any]) -> bool:
    """Whether no edit of the card's message can have changed the field: a
    tool argument whose root is not an editable text (ruling G7)."""
    from oc8.runtime.approval_resume import EDITABLE_KEYS

    path = field.get("path")
    if field.get("source") != "arg" or not isinstance(path, str) or not path:
        return False
    return _PATH_ROOT.split(path, maxsplit=1)[0] not in EDITABLE_KEYS


def _compared(
    payload: Mapping[str, Any], verdict: Mapping[str, Any]
) -> tuple[dict[str, Any], Decimal] | None:
    compared = verdict.get("compared")
    if not isinstance(compared, Mapping) or not isinstance(compared.get("field"), Mapping):
        return None
    value = _positive(compared.get("value"))
    field = dict(compared["field"])
    if value is None:
        return None
    if payload.get("edited_arguments") is not None and not _untouched_by_edit(field):
        return None
    return field, value


def recipients_of(verdict: Mapping[str, Any]) -> tuple[tuple[str, ...] | None, bool]:
    """The card's recipients term (`verdict["recipients"]`) as `(domains,
    unclear)`: the sorted domains and False for a well-formed
    `{"domains": [...]}` (a non-empty list of distinct canonical domains),
    `(None, True)` for `{"unclear": True}` or any other, malformed term
    (fail closed), and `(None, False)` when the card has none."""
    term = verdict.get("recipients")
    if term is None:
        return None, False
    if isinstance(term, Mapping) and set(term) == {"domains"}:
        raw = term["domains"]
        if (
            isinstance(raw, list)
            and raw
            and all(isinstance(d, str) and canonical_domain(d) == d for d in raw)
            and len(set(raw)) == len(raw)
        ):
            return tuple(sorted(raw)), False
    return None, True


def _recipient_json(signal: Signal) -> dict[str, Any] | None:
    if signal.domains is not None:
        return {"domains": list(signal.domains)}
    return {"unclear": True} if signal.unclear else None


def _root_id(approval: m.ApprovalRequest) -> uuid.UUID:
    """The card a decision counts under: a department stage's person card,
    else the card itself (ruling G5)."""
    info = (approval.payload or {}).get("direct_access")
    raw = info.get("member_approval_id") if isinstance(info, Mapping) else None
    if raw:
        try:
            return uuid.UUID(str(raw))
        except ValueError:
            pass
    return approval.id


def signal_of(
    approval: m.ApprovalRequest, *, via: str | None
) -> tuple[ActionKey, uuid.UUID, Signal] | None:
    """The signal a decided card gives: its action, the root card it counts
    under and the decision; None when it teaches nothing (module docstring).
    Pure: reads the card only."""
    key = card_key(approval)
    decision = approval.status if approval.status in repo.DECIDED_STATUSES else None
    if (
        key is None
        or decision is None
        or via in NOT_SIGNAL_VIAS
        or approval.decided_by is None
        or approval.decided_at is None
    ):
        return None
    if decision == "approved" and repo.department_after_person(approval) is not None:
        # The person's stage: the department's answer is the one that counts.
        return None
    payload = approval.payload or {}
    verdict = payload["guardrail"]
    compared = _compared(payload, verdict)
    condition = verdict.get("source") == "condition"
    rule_id = verdict.get("rule_id") if condition else None
    domains, unclear = recipients_of(verdict)
    signal = Signal(
        decision=cast(Any, decision),
        hold="condition" if condition else "plain",
        decided_by=approval.decided_by,
        decided_at=approval.decided_at,
        value=compared[1] if compared else None,
        value_field=compared[0] if compared else None,
        rule_id=rule_id if isinstance(rule_id, str) else None,
        domains=domains,
        unclear=unclear,
    )
    return key, _root_id(approval), signal


def schedule_rule_signal(db: AsyncSession, *, approval: m.ApprovalRequest, via: str | None) -> None:
    """Once the decision on `approval` commits, record its signal in the
    background. Nothing is read or written in the decision's transaction.
    Never raises."""
    try:
        if signal_of(approval, via=via) is None:
            return
        tenant_id, approval_id = approval.tenant_id, approval.id

        async def _job() -> None:
            await record_rule_signal(tenant_id, approval_id, via=via)

        background.after_commit(db, _job, what=f"recording the rule signal of {approval_id}")
    except Exception:
        logger.warning("learning: could not schedule a rule signal", exc_info=True)


async def version_rules(
    db: AsyncSession, agent: m.Agent, version_id: uuid.UUID | None
) -> GuardrailSet | None:
    """The rules of one of the agent's versions; None without the version."""
    from oc8.agents.versioning import version_payload

    if version_id is None:
        return None
    version = await db.get(m.AgentVersion, version_id)
    if version is None or version.agent_id != agent.id:
        return None
    stored = version_payload(version).get("guardrails")
    return parse_guardrails(stored or None, strict=False)


async def _insert_signal(db: AsyncSession, values: dict[str, Any]) -> bool:
    """Insert one signal; False when its root card already has one."""
    result = await db.execute(
        insert(m.RuleSignal)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["approval_id"])
        .returning(m.RuleSignal.id)
    )
    return result.scalar_one_or_none() is not None


async def _record(
    db: AsyncSession, tenant_id: uuid.UUID, approval_id: uuid.UUID, *, via: str | None
) -> bool:
    from oc8.learning.calls import learning_switched_on
    from oc8.learning.outcomes import teaches
    from oc8.runtime.approval_resume import run_of_decided_approval

    card = await repo.decided_tool_card(db, approval_id=approval_id)
    found = signal_of(card, via=via) if card is not None else None
    if card is None or found is None or card.tenant_id != tenant_id:
        return False
    key, root_id, signal = found
    if await cards_of_another(db, {card.id}, name=key.connection):
        return False
    run = await run_of_decided_approval(db, approval_id)
    if run is None or run.tenant_id != tenant_id or not await teaches(db, run):
        return False
    agent = await db.get(m.Agent, key.agent_id)
    if (
        agent is None
        or agent.tenant_id != tenant_id
        or agent.deleted_at is not None
        or agent.is_tenant_assistant
        or not await learning_switched_on(db, agent=agent, tenant_id=tenant_id)
    ):
        return False
    pinned = await version_rules(db, agent, run.agent_version_id)
    published = await version_rules(db, agent, agent.current_version_id)
    if pinned is None or published is None:
        return False
    marker = action_marker(published, key)
    if action_marker(pinned, key) != marker:
        return False
    tiers = await tool_tiers(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
    harm = await tool_harm(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
    if refuses_suggestion(tiers, harm, tier=key.tier, pattern="domains"):
        # The most permissive gate: a tool no pattern may be suggested on
        # (it deletes, or cannot be undone without sending), whatever tier
        # this call had, has none of its calls counted; nor an outward call
        # while the listing is cold (it may hide a delete). An irreversible
        # send is counted, for pattern 3 only (decision 4).
        return False
    rule_id, value, value_field = signal.rule_id, signal.value, signal.value_field
    if signal.hold == "condition":
        dept = await db.get(m.Department, agent.department_id)
        targets = raise_targets(
            published,
            key,
            tool_tiers=tiers,
            locked=admin_rule_ids(published, admin_frame_of(dept)),
        )
        target = targets.get(rule_id) if rule_id is not None else None
        if target is None or value_field is None or dict(target.field) != dict(value_field):
            rule_id, value, value_field = None, None, None
    if value is None:
        value_field = None
    inserted = await _insert_signal(
        db,
        {
            "id": uuid.uuid4(),
            "tenant_id": tenant_id,
            "agent_id": key.agent_id,
            "approval_id": root_id,
            "connection": key.connection,
            "tool": key.tool,
            "own_action": key.own_action or "",
            "tier": key.tier,
            "decision": signal.decision,
            "hold": signal.hold,
            "rule_id": rule_id,
            "value_field": dict(value_field) if value_field is not None else None,
            "value": value,
            "recipient_domains": _recipient_json(signal),
            "decided_by": signal.decided_by,
            "marker": marker,
            "decided_at": signal.decided_at,
        },
    )
    if inserted:
        from oc8.learning.rule_suggestions import guarded_refresh

        await guarded_refresh(db, agent=agent, key=key, current=published)
    return inserted


async def record_rule_signal(
    tenant_id: uuid.UUID, approval_id: uuid.UUID, *, via: str | None
) -> None:
    """The job: record the signal of the decided card `approval_id`, on a
    session of its own. Idempotent (one row per root card). Never raises."""
    try:
        async with tenant_session(tenant_id) as db:
            await _record(db, tenant_id, approval_id, via=via)
    except Exception:
        logger.warning("learning: could not record a rule signal", exc_info=True)


async def prune_rule_signals(
    db: AsyncSession, *, tenant_id: uuid.UUID, now: dt.datetime | None = None
) -> int:
    """Delete the tenant's signals decided more than `SIGNAL_RETENTION` ago
    (one decided exactly that long ago is kept, as the patterns count it);
    how many were deleted."""
    cutoff = (now or dt.datetime.now(dt.UTC)) - SIGNAL_RETENTION
    result = await db.execute(
        delete(m.RuleSignal)
        .where(m.RuleSignal.tenant_id == tenant_id, m.RuleSignal.decided_at < cutoff)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


__all__ = [
    "SIGNAL_SOURCES",
    "card_key",
    "prune_rule_signals",
    "recipients_of",
    "record_rule_signal",
    "schedule_rule_signal",
    "signal_of",
    "version_rules",
]
