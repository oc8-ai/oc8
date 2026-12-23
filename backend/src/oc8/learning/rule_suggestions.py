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
   - the pattern's gate refuses it (`catalog.refuses_suggestion`, with
     `catalog.tool_tiers` and `catalog.tool_harm`), whatever tier the counted
     calls had. "always" and "up to" never on a tool that deletes or cannot
     be undone, or whose tiers hold one of `NO_SUGGESTION_TIERS`; "domains"
     never on a tool that deletes or is irreversible without sending, but on
     an irreversible send (decision 4) -- there only "domains" is looked for
     (`DomainContext.domains_only`), and the row says so
     (`proposal["irreversible_send"]`);
   - the key is outward and `catalog.tool_tiers` is empty (a cold or unknown
     listing): outward hides a deleting tier that only a warm listing shows
     (`catalog.tiers_refuse_suggestion`); an irreversible send needs a warm
     listing at any tier;
   - a "domains" pattern on a tool whose capa declares no recipient path
     (`catalog_offers_recipients`): a domains rule never loosens there;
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
   A decided row is never overwritten (every write is guarded on `open`).

Pattern 3 (`rule_patterns.find_pattern`) gets a `DomainContext`: the
tenant's internal domains (`catalog.internal_domains`, never proposed);
every domain declined on the action (the new domains of a declined
"domains" row, any marker) or removed at accept (an accepted row's
`proposal["removed"]`), never proposed again; the domains of the
action's accepted learned rule (`learned_rule.accepted_domains`, kept in
the union); and whether the action
bears recipients, which keeps "always" off it -- the capa declares
recipient paths for the tool, or (undeclared) its schema names a recipient
field, or its listing is cold on an outward key (fail closed; a write key's
cold listing does not count, `_recipient_bearing`). The signals carry their
recipient domains (`agent_rule_signal.recipient_domains`, read as the
card's term is: malformed is unclear). Declines count per pattern family: a
declined "domains" row never blocks "always" or "up to", nor the reverse
(`_declines`).

The locks: the action's advisory lock (`lock_action`), then the suggestion
rows by guarded updates; the refresh never locks the agent row. An accept or
decline takes the agent row, then the same advisory lock, then the
suggestion row (`learned_rule._decidable`), so it never interleaves with a
refresh of its action.

Every new suggestion is audited (`AUDIT_CREATED`, by the system), told to the
agent's editors (`notify.announce_rule_suggestion`, once per window) and
announced live after commit (`EVENT`, ids only). A superseded one is audited
(`AUDIT_SUPERSEDED`, `reason` "evidence" or "rules_changed").

Who is told: a person who may not see every run behind an "up to" or
"domains" suggestion gets none of it, on any way out (`visible_to`), and
decides it like one that does not exist (`learned_rule._decidable`).

What travels: the row's evidence holds counts, member ids, the ids of the
decided cards behind it (never sent) and the highest
approved / lowest rejected value -- the one compared value per signal --
and, for "domains", the count per newly proposed domain; the proposal holds
domains, never an address (D1).
Audits, notifications and events carry no member names, no values, no
suggested bound or domain and no other record data. Bounds are written as
plain decimals (`format(b, "f")`), never in exponent form.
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
    RECIPIENTS_FIELD,
    ActionEntry,
    ConnectionActions,
    ToolHarm,
    action_catalog,
    admin_frame_of,
    admin_rule_ids,
    internal_domains,
    refuses_suggestion,
    tool_harm,
    tool_tiers,
)
from oc8.guardrails.facts import _MAX_DEPTH
from oc8.guardrails.learned_rule import (
    ActionKey,
    LearnedTier,
    accepted_domains,
    action_marker,
    raise_targets,
    suggestion_fits,
)
from oc8.guardrails.model import GuardrailSet, parse_guardrails, rule_hash
from oc8.guardrails.recipients import is_recipient_name
from oc8.ids import uuid_or_none
from oc8.learning.rule_patterns import (
    PATTERN2_WINDOW,
    PATTERN3_WINDOW,
    SIGNAL_RETENTION,
    Declined,
    DomainContext,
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
#: In a row's evidence: the ids of the decided cards behind it. Never shown.
_APPROVALS: Final = "approvals"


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
        domains=[d for d in proposal.get("domains") or [] if isinstance(d, str)],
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


async def lock_action(db: AsyncSession, key: ActionKey) -> None:
    """A transaction advisory lock on the action: refreshes of one action
    run one after the other, each seeing the other's commit, and an accept
    or decline (`learned_rule._decidable`, between the agent row and the
    suggestion row) never interleaves with a refresh of its action."""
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
    out: list[Signal] = []
    for row in rows:
        domains, unclear = _recipients_of_row(row.recipient_domains)
        out.append(
            Signal(
                decision=cast(Any, row.decision),
                hold=cast(Any, row.hold),
                decided_by=row.decided_by,
                decided_at=row.decided_at,
                value=row.value,
                value_field=row.value_field,
                rule_id=row.rule_id,
                domains=domains,
                unclear=unclear,
                approval_id=row.approval_id,
            )
        )
    return out


async def visible_to(
    db: AsyncSession, rows: Sequence[m.RuleSuggestion], *, member_id: uuid.UUID
) -> list[m.RuleSuggestion]:
    """Those of `rows` the member may be told of. The bound and the domains of
    a suggestion are what its runs read, so it is withheld whole unless they may
    see the content of every one of them; "always" holds counts only."""
    return [
        row
        for row in rows
        if row.pattern == "always" or not await _from_hidden_runs(db, row, member_id=member_id)
    ]


async def _from_hidden_runs(
    db: AsyncSession, row: m.RuleSuggestion, *, member_id: uuid.UUID
) -> bool:
    """Whether a decision behind the suggestion is on a run whose content the
    member may not see, or on one nobody can tell any more."""
    from oc8.data_rights.results import hidden_among
    from oc8.runtime.approval_resume import runs_of_decided_approvals

    stored = (row.evidence or {}).get(_APPROVALS)
    if isinstance(stored, list):
        cards = {uuid_or_none(card) for card in stored}
    else:
        cards = set(await _cards_still_told(db, row))
    runs = await runs_of_decided_approvals(db, {card for card in cards if card is not None})
    if not cards or cards - runs.keys():
        return True
    return bool(await hidden_among(db, runs.values(), member_id=member_id))


async def _cards_still_told(db: AsyncSession, row: m.RuleSuggestion) -> list[uuid.UUID]:
    """For a row written before the ids were kept with it: the cards of the
    signals it was made from. None once one of them is pruned, as whose run that
    was cannot be told: fewer are left than it counted. Only what `rule_patterns`
    counts is counted here, or another decision would stand in for that one."""
    up_to = row.pattern == "up_to"
    # As old as they were when it was last refreshed.
    signals = await _signals(db, suggestion_key(row), marker=row.marker, now=row.updated_at)
    window = PATTERN2_WINDOW if up_to else PATTERN3_WINDOW
    signals = [s for s in signals if dt.timedelta(0) <= row.updated_at - s.decided_at <= window]
    proposal, evidence = row.proposal or {}, row.evidence or {}
    new = set(evidence.get("domains") or {})
    changed = (proposal.get("target") or {}).get("rule_id")

    def counts(s: Signal) -> bool:
        if s.hold == "condition" and (not up_to or changed is None or s.rule_id != changed):
            return False
        if not up_to:
            return not s.unclear and bool(new.intersection(s.domains or ()))
        if s.value is None or s.value_field != proposal.get("field"):
            return False
        return s.decision == "rejected" or s.value > 0

    counted = [s for s in signals if counts(s)]
    for decision in ("approved", "rejected"):
        if sum(s.decision == decision for s in counted) < int(evidence.get(decision) or 0):
            return []
    if not up_to:
        # Not counted, but what they took out of the rule shows (`_pattern3`).
        counted += [s for s in signals if s.decision == "rejected" and s.domains]
    return [s.approval_id for s in counted if s.approval_id is not None]


def _recipients_of_row(stored: Any) -> tuple[tuple[str, ...] | None, bool]:
    """A signal's `recipient_domains` column as `(domains, unclear)`, read
    as the card's term is (`rule_signals.recipients_of`): a malformed value
    is unclear (fail closed), NULL is no recipient term."""
    from oc8.learning.rule_signals import recipients_of

    return recipients_of({"recipients": stored})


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


def _proposal_json(proposal: Proposal, *, harm: ToolHarm = "none") -> dict[str, Any]:
    """The row's proposal. A "domains" one also carries its domains, those
    the learned rule already holds, and whether the tool sends irreversibly
    (`harm`): a changed class is a changed proposal, so the refresh
    supersedes the row."""
    target = proposal.target
    extra: dict[str, Any] = {}
    if proposal.pattern == "domains":
        extra = {
            "domains": list(proposal.domains),
            "accepted": list(proposal.accepted),
            "irreversible_send": harm == "irreversible_send",
        }
    return {
        **extra,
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
    out: dict[str, Any] = {
        "approved": evidence.approved,
        "rejected": evidence.rejected,
        "highest_approved": _plain(evidence.highest_approved),
        "lowest_rejected": _plain(evidence.lowest_rejected),
        "approvers": dict(evidence.approvers),
        _APPROVALS: [str(card) for card in evidence.approvals],
    }
    if evidence.domains:
        out["domains"] = dict(evidence.domains)
    return out


def _declines(rows: Sequence[m.RuleSuggestion], proposal: Proposal) -> list[Declined]:
    """The declines that bear on `proposal`: every one but a "domains" one
    for "always"; for an "up to", an "always" decline and those on the same
    field; for a "domains" one only "domains" declines (whose domains
    `DomainContext.declined` already leaves out). Declines are per pattern
    family."""
    out: list[Declined] = []
    for row in rows:
        if (row.pattern == "domains") != (proposal.pattern == "domains"):
            continue
        if proposal.pattern == "domains":
            out.append(Declined(pattern="domains", bound=None))
            continue
        field = (row.proposal or {}).get("field")
        if (
            proposal.pattern == "always"
            or row.pattern == "always"
            or (proposal.field is not None and field == dict(proposal.field))
        ):
            out.append(Declined(pattern=cast(Any, row.pattern), bound=row.bound))
    return out


async def _catalog_entry(
    db: AsyncSession, agent: m.Agent, key: ActionKey
) -> tuple[ConnectionActions | None, ActionEntry | None]:
    """The key's connection and tool, as the action catalog gives them."""
    for conn in await action_catalog(db, tenant_id=agent.tenant_id, connections=[key.connection]):
        return conn, next((a for a in conn.actions if a.tool == key.tool), None)
    return None, None


async def catalog_tier(db: AsyncSession, agent: m.Agent, key: ActionKey) -> str | None:
    """The tool's static tier, as the action catalog gives it."""
    _, action = await _catalog_entry(db, agent, key)
    return str(action.tier) if action is not None else None


def _offers(action: ActionEntry | None) -> bool:
    """Whether the catalog entry's fields hold `RECIPIENTS_FIELD`: its capa
    declares a recipient path for the tool, the only place a domains rule
    ever loosens."""
    return action is not None and RECIPIENTS_FIELD in action.fields


async def catalog_offers_recipients(db: AsyncSession, agent: m.Agent, key: ActionKey) -> bool:
    """`_offers` for the action's catalog entry."""
    _, action = await _catalog_entry(db, agent, key)
    return _offers(action)


#: How deep a tool's input schema is searched for a recipient-named field:
#: as deep as a call's arguments are read (`facts._MAX_DEPTH`).
_SCHEMA_DEPTH: Final = _MAX_DEPTH


def _schema_names_recipient(schema: Any, depth: int = 0) -> bool:
    """Whether an input schema has a recipient-named property
    (`recipients.is_recipient_name`) at any depth; too deep counts (fail
    closed)."""
    if depth > _SCHEMA_DEPTH:
        return True
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        if isinstance(props, Mapping) and any(
            isinstance(k, str) and is_recipient_name(k) for k in props
        ):
            return True
        return any(_schema_names_recipient(v, depth + 1) for v in schema.values())
    if isinstance(schema, list):
        return any(_schema_names_recipient(v, depth + 1) for v in schema)
    return False


def _recipient_bearing(
    conn: ConnectionActions | None, action: ActionEntry | None, *, tier: str
) -> bool:
    """Whether the tool may carry recipients, so "always" is never offered
    (controller ruling, fail closed): its capa declares recipient paths for
    it; or it is undeclared and its schema names a recipient field, or its
    listing is cold (the schema unknown) on an outward key. A cold listing
    on a write key does not count: the background refresh often runs on a
    cold, process-local listing, and an outward key with a cold listing is
    refused anyway (`catalog.tiers_refuse_suggestion`). A tool its capa
    declares without recipients (an empty list) bears none."""
    declared = (conn.recipient_fields or {}).get(action.tool) if conn and action else None
    if declared is not None:
        return bool(declared)
    if action is None or action.input_schema is None:
        return tier == "outward"
    return _schema_names_recipient(action.input_schema)


async def _declined_domains(db: AsyncSession, key: ActionKey) -> frozenset[str]:
    """Every domain a person declined on the action (the new domains of a
    declined "domains" row, any marker) or removed at accept (an accepted
    row's `removed`): never proposed again. A declined union declines only
    what it added: its `accepted` domains were already in the rule and stay
    in the next union."""
    out: set[str] = set()
    for row in await _rows(
        db,
        key,
        m.RuleSuggestion.pattern == "domains",
        m.RuleSuggestion.state.in_(("declined", "accepted")),
    ):
        proposal = row.proposal if isinstance(row.proposal, Mapping) else {}
        if row.state == "declined":
            out.update(_strings(proposal.get("domains")) - _strings(proposal.get("accepted")))
        else:
            out.update(_strings(proposal.get("removed")))
    return frozenset(out)


def _strings(raw: object) -> set[str]:
    """The strings of a stored list, or none."""
    return {d for d in raw if isinstance(d, str)} if isinstance(raw, list) else set()


async def _proposal(
    db: AsyncSession,
    *,
    agent: m.Agent,
    key: ActionKey,
    current: GuardrailSet,
    marker: str,
    now: dt.datetime,
) -> tuple[Proposal, ToolHarm] | None:
    """What the counted decisions support on the published rules, with the
    tool's harm class, or None (module docstring, step 2)."""
    tenant_id = agent.tenant_id
    if current.broken:
        return None
    tiers = await tool_tiers(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
    harm = await tool_harm(db, tenant_id=tenant_id, connection=key.connection, tool=key.tool)
    # The most permissive gate first: a tool no pattern is open to.
    if refuses_suggestion(tiers, harm, tier=key.tier, pattern="domains"):
        return None
    dept = await db.get(m.Department, agent.department_id)
    targets = raise_targets(
        current, key, tool_tiers=tiers, locked=admin_rule_ids(current, admin_frame_of(dept))
    )
    conn, action = await _catalog_entry(db, agent, key)
    offers = _offers(action)
    context = DomainContext(
        excluded=frozenset(await internal_domains(db, tenant_id=tenant_id)),
        declined=await _declined_domains(db, key),
        accepted=accepted_domains(current, key),
        recipient_bearing=offers or _recipient_bearing(conn, action, tier=key.tier),
        domains_only=harm == "irreversible_send",
    )
    signals = await _signals(db, key, marker=marker, now=now)
    proposal = find_pattern(signals, now=now, targets=targets, domains=context)
    if proposal is None:
        return None
    # Each pattern's own gate: "always" and "up to" never on a tool that
    # deletes or cannot be undone; "domains" only where the capa declares
    # the tool's recipients (a domains rule never loosens elsewhere).
    if refuses_suggestion(tiers, harm, tier=key.tier, pattern=proposal.pattern):
        return None
    if proposal.pattern == "domains" and not offers:
        return None
    if not suggestion_fits(current, key, proposal, tool_tiers=tiers):
        return None
    if key.own_action is not None and (str(action.tier) if action else None) != key.tier:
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
    return None if waiting else (proposal, harm)


def _resource(row: m.RuleSuggestion, **extra: Any) -> dict[str, Any]:
    """What the audit says of it: no bound and no domain, which are what its
    runs read and the audit's readers may not see (`visible_to`)."""
    return {
        "agent_id": str(row.agent_id),
        "suggestion_id": str(row.id),
        "connection": row.connection,
        "tool": row.tool,
        "own_action": row.own_action or None,
        "tier": row.tier,
        "pattern": row.pattern,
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
    harm: ToolHarm,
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
                proposal=_proposal_json(proposal, harm=harm),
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
    await lock_action(db, key)
    await db.refresh(agent, ["current_version_id"])
    published = await version_rules(db, agent, agent.current_version_id)
    if published is None:
        return None
    current = published
    marker = action_marker(current, key)
    found = await _proposal(db, agent=agent, key=key, current=current, marker=marker, now=now)
    proposal: Proposal | None = None
    harm: ToolHarm = "none"
    if found is not None:
        proposal, harm = found
    changed = False
    for row in await _rows(db, key, m.RuleSuggestion.state == "open"):
        if (
            proposal is not None
            and row.marker == marker
            and row.pattern == proposal.pattern
            and row.bound == proposal.bound
            and row.proposal == _proposal_json(proposal, harm=harm)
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
        created = await _create(
            db, agent=agent, key=key, proposal=proposal, harm=harm, marker=marker, now=now
        )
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
    switching learning back on shows them again. Before a person is told of
    one: `visible_to`."""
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
    "catalog_offers_recipients",
    "catalog_tier",
    "guarded_refresh",
    "lock_action",
    "open_suggestions",
    "refresh_suggestion",
    "suggestion_key",
    "suggestion_row_words",
    "supersede",
    "visible_to",
]
