"""Rule suggestions from approvals: at most one open per action and tier.

A suggestion (`agent_rule_suggestion`) is what the counted decisions on one
action (`ActionKey`) support right now (`rule_patterns.find_pattern`). It is
never applied by itself: only a person who may edit the agent accepts it
(`guardrails.learned_rule`, Task 8). This module keeps the row in step with
the evidence and the published rules.

When:

- after a decision's signal was recorded (`rule_signals`), in that
  background job's session, in a SAVEPOINT: `refresh_suggestion`. A failure
  is logged and the signal is kept;
- at every publish (`agents.versioning.publish_version`), in the publish's
  transaction, in a SAVEPOINT: `after_publish`. A failure is logged and
  never fails the publish.

`refresh_suggestion`, under a transaction advisory lock on the action (two
decisions committing at once leave one open row; the partial unique index
`ux_agent_rule_suggestion_open` backs it):

1. counts only the signals recorded under the marker of the published rules
   (`action_marker`) within `SIGNAL_RETENTION`, so a publish that changed the
   action starts the count afresh and a draft save resets nothing;
2. makes no suggestion -- and supersedes an open one -- when:
   - learning is switched off for the agent or tenant (then nothing is
     touched at all);
   - the tool deletes or cannot be undone (`catalog.deletes_or_irreversible`,
     or `catalog.tool_tiers` holds a tier of `NO_SUGGESTION_TIERS`), whatever
     tier the counted calls had;
   - the key is outward and `catalog.tool_tiers` is empty (a cold or unknown
     listing): outward hides a deleting tier that only a warm listing shows
     (`catalog.tiers_refuse_suggestion`);
   - the published set is broken;
   - no pattern fits, or it no longer fits the rules (`suggestion_fits`:
     another rule of the person's names the action, the raised bound's rule
     changed). A kindless rule is raised in place only on a tool called at
     that one tier (`raise_targets`, `tool_tiers == {tier}`; an empty set
     from a cold listing raises nothing);
   - an own action whose tool's catalog tier is not the key's tier (ruling
     G4: an own-action rule carries no kind);
   - an earlier decline blocks it (`rule_patterns.blocked`), or a suggestion
     accepted on the same marker still waits to be published;
3. keeps the open row when the pattern, bound and proposal are unchanged,
   refreshing only its evidence; otherwise supersedes it and opens a new one.

Every new suggestion is audited (`AUDIT_CREATED`, by the system), told to the
agent's editors (`notify.announce_rule_suggestion`, once per window) and
announced live after commit (`EVENT`, ids only). A superseded one is audited
(`AUDIT_SUPERSEDED`, `reason` "evidence" or "rules_changed").

What travels: the row's evidence holds counts, member ids and the highest
approved / lowest rejected value -- the one compared value per signal (D1).
Audits, notifications and events carry no member names, no compared values
and no other record data; the audit's bound is the suggested rule's own
number. Bounds are written as plain decimals (`format(b, "f")`), never in
exponent form.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final, cast

from sqlalchemy import ColumnElement, and_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import append_event
from oc8.guardrails.catalog import (
    action_catalog,
    admin_frame_of,
    admin_rule_ids,
    deletes_or_irreversible,
    tiers_refuse_suggestion,
    tool_tiers,
)
from oc8.guardrails.learned_rule import (
    ActionKey,
    LearnedTier,
    action_marker,
    raise_targets,
    suggestion_fits,
)
from oc8.guardrails.model import GuardrailSet, parse_guardrails, rule_hash
from oc8.learning.rule_patterns import (
    SIGNAL_RETENTION,
    Declined,
    Evidence,
    Proposal,
    Signal,
    blocked,
    find_pattern,
)
from oc8.realtime.bus import get_event_bus

logger = logging.getLogger(__name__)

AUDIT_CREATED: Final = "agent.guardrails.suggestion_created"
AUDIT_SUPERSEDED: Final = "agent.guardrails.suggestion_superseded"
#: Tenant event: {"agent_id"} -- ids only, the bus is tenant-wide.
EVENT: Final = "agent.rule_suggestion"


def suggestion_key(row: m.RuleSuggestion) -> ActionKey:
    """The action a suggestion row is about."""
    return ActionKey(
        agent_id=row.agent_id,
        connection=row.connection,
        tool=row.tool,
        own_action=row.own_action or None,
        tier=cast(LearnedTier, row.tier),
    )


def suggestion_row_words(row: m.RuleSuggestion) -> dict[str, str]:
    """What an open suggestion would do, in German and English
    (`guardrail_words.suggestion_words`). The bound is the rule's own number,
    never the approved or rejected values behind it."""
    from oc8.copilot.guardrail_words import suggestion_words

    proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
    target = proposal.get("target")
    field = proposal.get("field")
    old = target.get("old_bound") if isinstance(target, Mapping) else None
    return suggestion_words(
        pattern=row.pattern,
        change="raise_bound" if isinstance(target, Mapping) else "new_rule",
        bound=None if row.bound is None else float(row.bound),
        old_bound=None if old is None else float(old),
        value_kind="eur"
        if isinstance(field, Mapping) and field.get("key") == "value_eur"
        else "number",
    )


def _plain(value: Decimal | None) -> str | None:
    """A bound or value as a plain decimal: never `1.9E+3`."""
    return None if value is None else format(value, "f")


def _key_filter(model: type[m.RuleSignal] | type[m.RuleSuggestion], key: ActionKey) -> list[Any]:
    return [
        model.agent_id == key.agent_id,
        model.connection == key.connection,
        model.tool == key.tool,
        model.own_action == (key.own_action or ""),
        model.tier == key.tier,
    ]


async def _lock(db: AsyncSession, key: ActionKey) -> None:
    """A transaction advisory lock on the action: refreshes of one action
    run one after the other, each seeing the other's commit."""
    raw = json.dumps([str(key.agent_id), key.connection, key.tool, key.own_action, key.tier])
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('rule-suggestion:' || :key))"),
        {"key": raw},
    )


async def _signals(
    db: AsyncSession, key: ActionKey, *, marker: str, now: dt.datetime
) -> list[Signal]:
    rows = (
        await db.execute(
            select(m.RuleSignal).where(
                *_key_filter(m.RuleSignal, key),
                m.RuleSignal.marker == marker,
                m.RuleSignal.decided_at >= now - SIGNAL_RETENTION,
            )
        )
    ).scalars()
    return [
        Signal(
            decision=cast(Any, row.decision),
            hold=cast(Any, row.hold),
            decided_by=row.decided_by,
            decided_at=row.decided_at,
            value=row.value,
            value_field=row.value_field,
            rule_id=row.rule_id,
        )
        for row in rows
    ]


async def _rows(
    db: AsyncSession, key: ActionKey, *where: ColumnElement[bool]
) -> list[m.RuleSuggestion]:
    return list(
        (
            await db.execute(
                select(m.RuleSuggestion)
                .where(*_key_filter(m.RuleSuggestion, key), *where)
                .order_by(m.RuleSuggestion.created_at)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )


def _proposal_json(proposal: Proposal) -> dict[str, Any]:
    target = proposal.target
    return {
        "change": "raise_bound" if target is not None else "new_rule",
        "field": dict(proposal.field) if proposal.field is not None else None,
        "target": (
            {
                "rule_id": target.rule_id,
                "rule_hash": target.rule_hash,
                "condition": target.condition,
                "old_bound": _plain(target.old_bound),
            }
            if target is not None
            else None
        ),
    }


def _evidence_json(evidence: Evidence) -> dict[str, Any]:
    return {
        "approved": evidence.approved,
        "rejected": evidence.rejected,
        "highest_approved": _plain(evidence.highest_approved),
        "lowest_rejected": _plain(evidence.lowest_rejected),
        "approvers": dict(evidence.approvers),
    }


def _declines(rows: Sequence[m.RuleSuggestion], proposal: Proposal) -> list[Declined]:
    """The declines that bear on `proposal`: every one for "always"; for an
    "up to", an "always" decline and those on the same field."""
    out: list[Declined] = []
    for row in rows:
        field = (row.proposal or {}).get("field")
        if (
            proposal.pattern == "always"
            or row.pattern == "always"
            or (proposal.field is not None and field == dict(proposal.field))
        ):
            out.append(Declined(pattern=cast(Any, row.pattern), bound=row.bound))
    return out


async def catalog_tier(db: AsyncSession, agent: m.Agent, key: ActionKey) -> str | None:
    """The tool's static tier, as the action catalog gives it."""
    for conn in await action_catalog(db, tenant_id=agent.tenant_id, connections=[key.connection]):
        for action in conn.actions:
            if action.tool == key.tool:
                return str(action.tier)
    return None


async def _proposal(
    db: AsyncSession,
    *,
    agent: m.Agent,
    key: ActionKey,
    current: GuardrailSet,
    marker: str,
    now: dt.datetime,
) -> Proposal | None:
    """What the counted decisions support on the published rules, or None
    (module docstring, step 2)."""
    tenant_id = agent.tenant_id
    if current.broken:
        return None
    tiers = await tool_tiers(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
    if tiers_refuse_suggestion(tiers, tier=key.tier) or await deletes_or_irreversible(
        db, tenant_id=tenant_id, connection=key.connection, tool=key.tool
    ):
        return None
    dept = await db.get(m.Department, agent.department_id)
    targets = raise_targets(
        current, key, tool_tiers=tiers, locked=admin_rule_ids(current, admin_frame_of(dept))
    )
    signals = await _signals(db, key, marker=marker, now=now)
    proposal = find_pattern(signals, now=now, targets=targets)
    if proposal is None or not suggestion_fits(current, key, proposal, tool_tiers=tiers):
        return None
    if key.own_action is not None and await catalog_tier(db, agent, key) != key.tier:
        return None
    if blocked(
        proposal, _declines(await _rows(db, key, m.RuleSuggestion.state == "declined"), proposal)
    ):
        return None
    waiting = await _rows(
        db,
        key,
        m.RuleSuggestion.state == "accepted",
        m.RuleSuggestion.published.is_not(True),
        m.RuleSuggestion.marker == marker,
    )
    return None if waiting else proposal


def _resource(row: m.RuleSuggestion, **extra: Any) -> dict[str, Any]:
    return {
        "agent_id": str(row.agent_id),
        "suggestion_id": str(row.id),
        "connection": row.connection,
        "tool": row.tool,
        "own_action": row.own_action or None,
        "tier": row.tier,
        "pattern": row.pattern,
        "bound": _plain(row.bound),
        **extra,
    }


def announce_live(db: AsyncSession, agent: m.Agent) -> None:
    """`EVENT` once the root transaction commits; never raises. Also sent by
    the accept and decline routes, so every editor's banner refreshes."""
    from oc8.realtime.emit import publish_after_commit

    tenant_id, agent_id = agent.tenant_id, agent.id

    async def _publish() -> None:
        await get_event_bus().publish_event(
            tenant_id, EVENT, {"agent_id": str(agent_id)}, source=f"oc8/agent/{agent_id}"
        )

    try:
        publish_after_commit(db, _publish)
    except Exception:
        logger.warning("learning: could not queue the rule suggestion event", exc_info=True)


async def supersede(
    db: AsyncSession, row: m.RuleSuggestion, *, reason: str, now: dt.datetime
) -> None:
    """Supersede the row if it is still open, audited (`AUDIT_SUPERSEDED`,
    by the system, with `reason`); a decided row is left as it is."""
    result = await db.execute(
        update(m.RuleSuggestion)
        .where(m.RuleSuggestion.id == row.id, m.RuleSuggestion.state == "open")
        .values(state="superseded", decided_at=now, updated_at=now)
        .returning(m.RuleSuggestion.id)
        .execution_options(synchronize_session=False)
    )
    if result.scalar_one_or_none() is None:
        return
    await db.refresh(row)
    await append_event(
        db,
        tenant_id=row.tenant_id,
        actor_type="system",
        actor_id=None,
        category="authz",
        action=AUDIT_SUPERSEDED,
        resource=_resource(row, reason=reason),
        reason=reason,
    )


async def _create(
    db: AsyncSession,
    *,
    agent: m.Agent,
    key: ActionKey,
    proposal: Proposal,
    marker: str,
    now: dt.datetime,
) -> m.RuleSuggestion | None:
    from oc8.learning.notify import announce_rule_suggestion

    new_id = uuid.uuid4()
    inserted = (
        await db.execute(
            insert(m.RuleSuggestion)
            .values(
                id=new_id,
                tenant_id=agent.tenant_id,
                agent_id=key.agent_id,
                connection=key.connection,
                tool=key.tool,
                own_action=key.own_action or "",
                tier=key.tier,
                pattern=proposal.pattern,
                state="open",
                bound=proposal.bound,
                proposal=_proposal_json(proposal),
                evidence=_evidence_json(proposal.evidence),
                marker=marker,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=["agent_id", "connection", "tool", "own_action", "tier"],
                index_where=text("state = 'open'"),
            )
            .returning(m.RuleSuggestion.id)
        )
    ).scalar_one_or_none()
    if inserted is None:
        # Another refresh holds the open row (the lock makes this rare).
        found = await _rows(db, key, m.RuleSuggestion.state == "open")
        return found[0] if found else None
    row = await db.get(m.RuleSuggestion, new_id)
    assert row is not None
    await append_event(
        db,
        tenant_id=agent.tenant_id,
        actor_type="system",
        actor_id=None,
        category="authz",
        action=AUDIT_CREATED,
        resource=_resource(
            row, approved=proposal.evidence.approved, rejected=proposal.evidence.rejected
        ),
    )
    await announce_rule_suggestion(db, agent=agent, suggestion=row)
    return row


async def refresh_suggestion(
    db: AsyncSession,
    *,
    agent: m.Agent,
    key: ActionKey,
    current: GuardrailSet,
    now: dt.datetime | None = None,
) -> m.RuleSuggestion | None:
    """Bring the action's open suggestion in step with its counted decisions
    on the published rules (module docstring); the open suggestion
    afterwards, or None. `current` is the caller's view of the published
    rules; they are read again under the lock, so a publish that committed
    before the lock never opens a row on the old marker (no readable
    published version: nothing is touched). A publish still uncommitted
    while this runs is not seen: the refresh can open a row on the old
    marker, and its `after_publish` may have run before that row existed;
    such a row is refused as `stale` at accept (`learned_rule._still_fits`
    re-reads the marker) and superseded then, or by the next refresh. Only
    an open row's evidence is updated; one decided meanwhile is left as it
    is. With learning switched off nothing is touched and None is returned.
    Raises on a database failure: the caller runs it in a SAVEPOINT."""
    from oc8.learning.calls import learning_switched_on
    from oc8.learning.rule_signals import version_rules

    if not await learning_switched_on(db, agent=agent, tenant_id=agent.tenant_id):
        return None
    now = now or dt.datetime.now(dt.UTC)
    await _lock(db, key)
    await db.refresh(agent, ["current_version_id"])
    published = await version_rules(db, agent, agent.current_version_id)
    if published is None:
        return None
    current = published
    marker = action_marker(current, key)
    proposal = await _proposal(db, agent=agent, key=key, current=current, marker=marker, now=now)
    changed = False
    for row in await _rows(db, key, m.RuleSuggestion.state == "open"):
        if (
            proposal is not None
            and row.marker == marker
            and row.pattern == proposal.pattern
            and row.bound == proposal.bound
            and row.proposal == _proposal_json(proposal)
        ):
            # The same suggestion on fresher evidence: no audit, no notice.
            updated = (
                await db.execute(
                    update(m.RuleSuggestion)
                    .where(m.RuleSuggestion.id == row.id, m.RuleSuggestion.state == "open")
                    .values(evidence=_evidence_json(proposal.evidence), updated_at=now)
                    .returning(m.RuleSuggestion.id)
                    .execution_options(synchronize_session=False)
                )
            ).scalar_one_or_none()
            await db.refresh(row)
            if updated is None:
                # Decided meanwhile: it keeps the evidence it was decided on.
                if changed:
                    announce_live(db, agent)
                return None
            return row
        reason = "rules_changed" if row.marker != marker else "evidence"
        await supersede(db, row, reason=reason, now=now)
        changed = True
    created = None
    if proposal is not None:
        created = await _create(db, agent=agent, key=key, proposal=proposal, marker=marker, now=now)
        changed = changed or created is not None
    if changed:
        announce_live(db, agent)
    return created


async def guarded_refresh(
    db: AsyncSession, *, agent: m.Agent, key: ActionKey, current: GuardrailSet
) -> None:
    """`refresh_suggestion` in a SAVEPOINT: a failure is logged and rolls
    back only the refresh. Never raises."""
    try:
        await db.flush()
        async with db.begin_nested():
            await refresh_suggestion(db, agent=agent, key=key, current=current)
    except Exception:
        logger.warning("learning: could not refresh a rule suggestion", exc_info=True)


async def _after_publish(db: AsyncSession, agent: m.Agent, payload: Mapping[str, Any]) -> None:
    # Parsed as `rule_signals.version_rules` does, so the markers agree.
    gs = parse_guardrails(payload.get("guardrails") or None, strict=False)
    now = dt.datetime.now(dt.UTC)
    rows = (
        await db.execute(
            select(m.RuleSuggestion)
            .where(
                m.RuleSuggestion.agent_id == agent.id,
                or_(
                    m.RuleSuggestion.state == "open",
                    and_(
                        m.RuleSuggestion.state == "accepted",
                        m.RuleSuggestion.published.is_not(True),
                    ),
                ),
            )
            .order_by(m.RuleSuggestion.created_at)
            .execution_options(populate_existing=True)
        )
    ).scalars()
    live = {(r.id, rule_hash(r)) for r in gs.rules if r.accepted}
    published: list[uuid.UUID] = []
    changed = False
    for row in list(rows):
        if row.state == "open":
            if action_marker(gs, suggestion_key(row)) != row.marker:
                await supersede(db, row, reason="rules_changed", now=now)
                changed = True
        elif (row.rule_id, row.rule_hash) in live:
            published.append(row.id)
    if published:
        await db.execute(
            update(m.RuleSuggestion)
            .where(m.RuleSuggestion.id.in_(published))
            .values(published=True, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        changed = True
    if changed:
        announce_live(db, agent)


async def after_publish(db: AsyncSession, agent: m.Agent, payload: Mapping[str, Any]) -> None:
    """Called at every publish (`agents.versioning.publish_version`), inside
    its transaction, with the version just published: supersede each open
    suggestion whose action's marker moved (`reason` "rules_changed": its
    counts start afresh), and mark accepted ones whose rule this version puts
    in effect (`(rule_id, rule_hash)`) as published. In a SAVEPOINT: a
    failure is logged and never fails the publish.

    A SAVEPOINT in the caller's transaction, against `learning.outcomes`'
    advice, on purpose: the publish path's `after_commit` listeners all check
    `in_nested_transaction()` (a released SAVEPOINT fires none of them early),
    and a publish never shares its transaction with a run, flow or batch
    transition whose hooks that advice protects.

    An accept (Task 8) writes its row's `accepted` shape (`rule_id`,
    `rule_hash`, `published=False`) and flushes before it publishes: the
    supersede's open-guard then skips it, and this stays the only writer of
    `published=True`."""
    await db.flush()
    try:
        async with db.begin_nested():
            await _after_publish(db, agent, payload)
    except Exception:
        logger.warning("learning: could not update rule suggestions at publish", exc_info=True)


async def open_suggestions(db: AsyncSession, *, agent: m.Agent) -> list[m.RuleSuggestion]:
    """The agent's open suggestions, oldest first; none while learning is
    switched off for the agent or its tenant. Hidden then, not superseded:
    switching learning back on shows them again."""
    from oc8.learning.calls import learning_switched_on

    if not await learning_switched_on(db, agent=agent, tenant_id=agent.tenant_id):
        return []
    return list(
        (
            await db.execute(
                select(m.RuleSuggestion)
                .where(
                    m.RuleSuggestion.agent_id == agent.id,
                    m.RuleSuggestion.tenant_id == agent.tenant_id,
                    m.RuleSuggestion.state == "open",
                )
                .order_by(m.RuleSuggestion.created_at)
            )
        ).scalars()
    )


__all__ = [
    "AUDIT_CREATED",
    "AUDIT_SUPERSEDED",
    "EVENT",
    "after_publish",
    "announce_live",
    "catalog_tier",
    "guarded_refresh",
    "open_suggestions",
    "refresh_suggestion",
    "suggestion_key",
    "suggestion_row_words",
    "supersede",
]
