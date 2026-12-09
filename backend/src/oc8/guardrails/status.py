"""Check statuses of an agent's rules (`agent_guardrail_rule_status`):
⏳ `pending`, ✅ `checkable`, ⚠️ `uncheckable`. A rule takes effect only
when it is accepted and `checkable` for its hash (`evaluate.in_effect`);
until then it counts strictly. Status is not content: the confirmation
grant never reads it (`tightening`, ruling I2).

`check_rule` is the Stage 1 check, deterministic and without a model. A
rule is `uncheckable` (`detail.reason`) when:

- `stage_not_available`: it uses a Stage 2 slot (`scope.own_action`, a
  record field or `check_path`);
- `unknown_tool`: it names a connection the agent's catalog does not
  hold, or a tool its connection does not offer (scope, `except_tools` or
  the limit's tools);
- `limit_scope_unsupported`: it has a limit on a kind or on every action;
- `field_not_offered`: **any** condition's field is not one the scope
  offers with that type (`catalog.scope_fields`) -- a capa key the
  connection's capa does not declare, the amount on a connection without a
  value spec, an argument the action does not take.

A rule is `pending` while the catalog is not known: none at all, or a
connection in scope without actions (`detail.reason` `catalog_unknown`) --
never `checkable` on a guess. A text-only rule is `pending` (nothing to
check yet), and so is a rule
whose only missing fields are arguments of a connection whose tool listing
this process does not hold (`schema_known` false, `detail.reason`
`schema_unknown`): the listing is per process, so a later refresh decides.
Anything else is `checkable`, with `detail.how` / `detail.how_en` ("So
prüft oc8 das").
An `uncheckable` rule means its action always needs approval.

Saving never waits (`upsert_statuses`): a new rule version gets its row at
once -- the check's verdict for an unconditional rule, `pending` for one
with conditions, a limit or only text -- and `schedule_refresh` starts
`refresh_statuses` in the background after the save commits:

1. a text-only rule is read (`instant.parse_instant`, else the
   interpreter with a 10 s timeout, at most `MAX_INTERPRETED` per run, and
   never while the refresh's own transaction is open:
   `interpret_pending` reads on a session it closes first); the proposal
   is stored as
   `interpretation` and the rule stays `pending` until the person accepts
   it. Text the interpreter cannot turn into a valid rule becomes
   `uncheckable` (`not_understood`, "konnte nicht übersetzt werden"); a
   timeout or a failed call leaves it `pending`, which counts strictly;
2. every rule not yet `checkable` is checked against the agent's
   connections (a `checkable` row keeps its verdict: the hash pins it); a
   row that stays `pending` is touched, so `GET` waits `STALE_AFTER`
   before it schedules again;
3. each accepted rule of the **published** version that is now
   `checkable` and has not taken effect gets `effective_since` and an
   `agent.guardrail_rule.took_effect` audit event -- without a republish.

`took_effect` does step 3 at publish. Marking is one conditional update,
so a rule is audited once however publish and refresh interleave. A lost
background task leaves rules `pending` (strict); `GET` re-schedules a
refresh for a pending row older than 60 s (`needs_refresh`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.guardrails.catalog import ConnectionActions, FieldOption, scope_fields
from oc8.guardrails.facts import VALUE_EUR, field_key
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    RuleScope,
    RuleStatus,
    is_text_only,
    parse_guardrails,
    rule_hash,
)

if TYPE_CHECKING:
    from oc8.guardrails.instant import RuleDraft

logger = logging.getLogger(__name__)

#: A pending row older than this, with no proposal, is re-scheduled by GET.
STALE_AFTER: Final = dt.timedelta(seconds=60)

#: Verdicts a re-check never revisits.
_FINAL_REASONS: frozenset[str] = frozenset({"not_understood", "stage_not_available"})

TOOK_EFFECT = "agent.guardrail_rule.took_effect"


# -- the check ----------------------------------------------------------------------


def _stage2(rule: GuardrailRule) -> bool:
    return rule.scope.own_action is not None or any(
        c.field.source == "record" or c.field.check_path is not None for c in rule.conditions
    )


def _how(option: FieldOption) -> tuple[str, str]:
    if option.ref.source == "arg":
        return (
            f"Feld '{option.label}' aus dem Aufruf",
            f"Field '{option.label}' from the call",
        )
    if option.ref.key == VALUE_EUR:
        return (
            f"'{option.label}', wie die Verbindung ihn aus dem Aufruf berechnet",
            f"'{option.label}', as the connection computes it from the call",
        )
    return (
        f"Wert '{option.label}', den die Verbindung aus dem Aufruf liest",
        f"Value '{option.label}' the connection reads from the call",
    )


def _listing_missing(scope: RuleScope, catalog: Sequence[ConnectionActions]) -> bool:
    """Whether a connection in scope has no tool listing in this process, so
    its arguments are not known here."""
    if scope.connection is not None:
        return any(c.connection == scope.connection and not c.schema_known for c in catalog)
    return any(not c.schema_known for c in catalog)


def _uncheckable(digest: str, reason: str, **more: Any) -> RuleStatus:
    return RuleStatus(digest, "uncheckable", {"reason": reason, **more})


def check_rule(rule: GuardrailRule, catalog: Sequence[ConnectionActions]) -> RuleStatus:
    """The rule's check status against `catalog`; see the module docstring."""
    digest = rule_hash(rule)
    if _stage2(rule):
        return _uncheckable(digest, "stage_not_available")
    if is_text_only(rule):
        return RuleStatus(digest, "pending", {})
    scope = rule.scope
    if not catalog:
        return RuleStatus(digest, "pending", {"reason": "catalog_unknown"})
    conn = next((c for c in catalog if c.connection == scope.connection), None)
    if scope.connection is not None and conn is None:
        return _uncheckable(digest, "unknown_tool", connection=scope.connection)
    in_scope = [conn] if conn is not None else list(catalog)
    if any(not c.actions for c in in_scope):
        return RuleStatus(digest, "pending", {"reason": "catalog_unknown"})
    if conn is not None:
        offered = {a.tool for a in conn.actions}
        named = ([scope.tool] if scope.tool else []) + list(scope.except_tools)
        if rule.limit is not None and rule.limit.tools:
            named += rule.limit.tools
        missing = [t for t in named if t not in offered]
        if missing:
            return _uncheckable(digest, "unknown_tool", tool=missing[0])
    if rule.limit is not None and (scope.connection is None or scope.kind is not None):
        return _uncheckable(digest, "limit_scope_unsupported")
    how_de: list[str] = []
    how_en: list[str] = []
    undecided = False
    if rule.conditions:
        fields = {field_key(f.ref): f for f in scope_fields(scope, catalog)}
        for cond in rule.conditions:
            option = fields.get(field_key(cond.field))
            if option is None or option.type != cond.type:
                if cond.field.source == "arg" and _listing_missing(scope, catalog):
                    undecided = True
                    continue
                return _uncheckable(
                    digest,
                    "field_not_offered",
                    field=cond.field.model_dump(mode="json", exclude_none=True),
                )
            de, en = _how(option)
            if de not in how_de:
                how_de.append(de)
                how_en.append(en)
    if undecided:
        return RuleStatus(digest, "pending", {"reason": "schema_unknown"})
    if rule.limit is not None:
        per = {"day": ("Tag", "day"), "hour": ("Stunde", "hour")}[rule.limit.per]
        how_de.append(f"Zählt die Aufrufe pro {per[0]}")
        how_en.append(f"Counts the calls per {per[1]}")
    if not how_de:
        how_de.append("Gilt für jeden Aufruf, ohne Bedingung")
        how_en.append("Applies to every call, unconditionally")
    return RuleStatus(digest, "checkable", {"how": "; ".join(how_de), "how_en": "; ".join(how_en)})


# -- rows ---------------------------------------------------------------------------


async def stored_statuses(
    db: AsyncSession, *, agent_id: uuid.UUID
) -> dict[tuple[str, str], m.AgentGuardrailRuleStatus]:
    """Every status row of the agent, by (rule id, rule hash)."""
    rows = (
        await db.execute(
            select(m.AgentGuardrailRuleStatus).where(
                m.AgentGuardrailRuleStatus.agent_id == agent_id
            )
        )
    ).scalars()
    return {(row.rule_id, row.rule_hash): row for row in rows}


def _first_status(rule: GuardrailRule, catalog: Sequence[ConnectionActions]) -> RuleStatus:
    """A new row's verdict at save: the check for an unconditional rule (it
    reads no field) or a Stage 2 one, `pending` for the background
    otherwise."""
    if _stage2(rule) or not (rule.conditions or rule.limit is not None or is_text_only(rule)):
        return check_rule(rule, catalog)
    return RuleStatus(rule_hash(rule), "pending", {})


async def _insert(
    db: AsyncSession, agent: m.Agent, rules: Sequence[tuple[GuardrailRule, RuleStatus]]
) -> None:
    """Rows for rule versions that have none; one that exists by now (a
    concurrent save or refresh) keeps its verdict."""
    if not rules:
        return
    await db.execute(
        pg_insert(m.AgentGuardrailRuleStatus)
        .values(
            [
                {
                    "id": uuid.uuid4(),
                    "tenant_id": agent.tenant_id,
                    "agent_id": agent.id,
                    "rule_id": rule.id,
                    "rule_hash": status.rule_hash,
                    "check": status.check,
                    "detail": dict(status.detail),
                }
                for rule, status in rules
            ]
        )
        .on_conflict_do_nothing(constraint="uq_agent_guardrail_rule_status_rule")
    )


async def upsert_statuses(
    db: AsyncSession,
    *,
    agent: m.Agent,
    gs: GuardrailSet,
    catalog: Sequence[ConnectionActions],
) -> None:
    """A status row for each rule version of `gs` that has none yet (module
    docstring). A row that exists keeps its verdict: the hash pins what was
    checked."""
    known = await stored_statuses(db, agent_id=agent.id)
    new: dict[tuple[str, str], tuple[GuardrailRule, RuleStatus]] = {}
    for rule in gs.rules:
        key = (rule.id, rule_hash(rule))
        if key not in known and key not in new:
            new[key] = (rule, _first_status(rule, catalog))
    await _insert(db, agent, list(new.values()))
    await db.flush()


# -- taking effect --------------------------------------------------------------------


async def _take_effect(
    db: AsyncSession,
    agent: m.Agent,
    gs: GuardrailSet,
    *,
    version_no: int | None,
    by: uuid.UUID | None,
) -> list[str]:
    known = await stored_statuses(db, agent_id=agent.id)
    started: list[str] = []
    for rule in gs.rules:
        row = known.get((rule.id, rule_hash(rule)))
        if not rule.accepted or row is None or row.check != "checkable":
            continue
        if row.effective_since is not None:
            continue
        # One conditional update: a concurrent publish or refresh marks it once.
        marked = (
            await db.execute(
                update(m.AgentGuardrailRuleStatus)
                .where(
                    m.AgentGuardrailRuleStatus.id == row.id,
                    m.AgentGuardrailRuleStatus.check == "checkable",
                    m.AgentGuardrailRuleStatus.effective_since.is_(None),
                )
                .values(effective_since=dt.datetime.now(dt.UTC))
                .returning(m.AgentGuardrailRuleStatus.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
        if marked is None:
            continue
        await db.refresh(row)
        started.append(rule.id)
        await append_event(
            db,
            tenant_id=agent.tenant_id,
            actor_type="operator" if by is not None else "system",
            actor_id=by,
            category="authz",
            action=TOOK_EFFECT,
            resource={
                "agent_id": str(agent.id),
                "rule_id": rule.id,
                "rule_hash": row.rule_hash,
                "version_no": version_no,
            },
        )
    await db.flush()
    return started


async def took_effect(
    db: AsyncSession,
    agent: m.Agent,
    payload: Mapping[str, Any],
    *,
    by: uuid.UUID | None,
    version_no: int | None = None,
) -> list[str]:
    """Mark and audit the rules that take effect with `payload` (the version
    just published); see the module docstring. Returns their ids."""
    stored = payload.get("guardrails")
    if not stored:
        return []
    gs = parse_guardrails(stored, strict=False)
    return await _take_effect(db, agent, gs, version_no=version_no, by=by)


# -- the background refresh -----------------------------------------------------------


async def agent_catalog(db: AsyncSession, agent: m.Agent) -> list[ConnectionActions]:
    """The actions of every connection assigned to the agent."""
    from oc8.guardrails.catalog import action_catalog
    from oc8.guardrails.runtime import assigned_policies

    dept = await db.get(m.Department, agent.department_id)
    frame = dict(dept.frame or {}) if dept is not None else {}
    narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
    connections = sorted(k for k, p in assigned_policies(frame, narrowing).items() if p.enabled)
    return await action_catalog(db, tenant_id=agent.tenant_id, connections=connections)


async def _published(
    db: AsyncSession, agent: m.Agent
) -> tuple[m.AgentVersion, dict[str, Any], GuardrailSet] | None:
    from oc8.agents.versioning import version_payload

    if agent.current_version_id is None:
        return None
    version = await db.get(m.AgentVersion, agent.current_version_id)
    if version is None:
        return None
    payload = version_payload(version)
    stored = payload.get("guardrails")
    if not stored:
        return None
    return version, payload, parse_guardrails(stored, strict=False)


def _draft_json(draft: RuleDraft) -> dict[str, Any]:
    return {
        "rule": draft.rule.model_dump(mode="json"),
        "understood_as_de": draft.understood_as_de,
        "understood_as_en": draft.understood_as_en,
        "via": draft.via,
        "hints": list(draft.hints),
    }


#: The most text-only rules one refresh hands to the model; the rest wait
#: for the next refresh (pending, strict).
MAX_INTERPRETED: Final = 5

Proposals = Mapping[tuple[str, str], "RuleDraft | str | None"]


def _all_rules(
    working: GuardrailSet, published: GuardrailSet | None
) -> dict[tuple[str, str], GuardrailRule]:
    rules: dict[tuple[str, str], GuardrailRule] = {}
    for rule in [*working.rules, *(published.rules if published else [])]:
        rules.setdefault((rule.id, rule_hash(rule)), rule)
    return rules


def _wants_proposal(rule: GuardrailRule, row: m.AgentGuardrailRuleStatus | None) -> bool:
    return is_text_only(rule) and (
        row is None or (row.check == "pending" and row.interpretation is None)
    )


async def interpret_pending(
    tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> dict[tuple[str, str], RuleDraft | str | None]:
    """Proposals for the agent's text-only rules that have none, by (rule
    id, hash): a draft, `"not_understood"`, or None (no answer; try again
    later). Reads in a session it closes before any model call; each call
    runs on its own short session. At most `MAX_INTERPRETED` model calls."""
    from oc8.copilot.guardrail_interpret import (
        GuardrailNotUnderstood,
        InterpreterUnavailable,
        interpret_rule_text,
    )
    from oc8.db.session import tenant_session
    from oc8.guardrails.catalog import internal_domains
    from oc8.guardrails.instant import parse_instant

    async with tenant_session(tenant_id) as db:
        agent = await db.get(m.Agent, agent_id)
        if agent is None or agent.tenant_id != tenant_id or agent.deleted_at is not None:
            return {}
        working = parse_guardrails(agent.guardrails or None, strict=False)
        published = await _published(db, agent)
        rules = _all_rules(working, published[2] if published else None)
        known = await stored_statuses(db, agent_id=agent.id)
        wanted = {k: r for k, r in rules.items() if _wants_proposal(r, known.get(k))}
        if not wanted:
            return {}
        catalog = await agent_catalog(db, agent)
        domains = await internal_domains(db, tenant_id=tenant_id)
        # Detached: only what the model choice and metering read.
        who = m.Agent(
            id=agent.id,
            tenant_id=agent.tenant_id,
            department_id=agent.department_id,
            model_config_id=agent.model_config_id,
        )
    out: dict[tuple[str, str], RuleDraft | str | None] = {}
    asked = 0
    for key, rule in wanted.items():
        hint = rule.scope if rule.scope != RuleScope() else None
        text = rule.text or ""
        draft = parse_instant(text, catalog=catalog, scope_hint=hint, internal_domains=domains)
        if draft is None:
            if asked >= MAX_INTERPRETED:
                continue
            asked += 1
            try:
                async with tenant_session(tenant_id) as db:
                    draft = await interpret_rule_text(
                        db,
                        tenant_id=tenant_id,
                        model_agent=who,
                        text=text,
                        catalog=catalog,
                        scope_hint=hint,
                    )
            except InterpreterUnavailable:
                out[key] = None
                continue
            except GuardrailNotUnderstood:
                out[key] = "not_understood"
                continue
        # Accepting the proposal replaces the text-only rule in place.
        out[key] = replace(draft, rule=draft.rule.model_copy(update={"id": rule.id}))
    return out


async def refresh_statuses(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    proposals: Proposals | None = None,
) -> list[str]:
    """Interpret, check and put into effect; see the module docstring.
    Returns the ids of the rules that took effect. Without `proposals` the
    text-only rules are interpreted first (`interpret_pending`, on sessions
    of its own); `db` is used only to write."""
    from oc8.guardrails.instant import RuleDraft

    if proposals is None:
        proposals = await interpret_pending(tenant_id, agent_id)
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.tenant_id != tenant_id or agent.deleted_at is not None:
        return []
    working = parse_guardrails(agent.guardrails or None, strict=False)
    published = await _published(db, agent)
    rules = _all_rules(working, published[2] if published else None)
    if not rules:
        return []
    catalog = await agent_catalog(db, agent)

    had = await stored_statuses(db, agent_id=agent.id)
    await _insert(
        db, agent, [(r, _first_status(r, catalog)) for k, r in rules.items() if k not in had]
    )
    known = await stored_statuses(db, agent_id=agent.id)
    now = dt.datetime.now(dt.UTC)
    for key, rule in rules.items():
        row = known.get(key)
        if row is None:
            continue
        if is_text_only(rule):
            if key not in proposals or not _wants_proposal(rule, row):
                continue
            found = proposals[key]
            if isinstance(found, RuleDraft):
                row.interpretation = _draft_json(found)
            elif found == "not_understood":
                row.check = "uncheckable"
                row.detail = {"reason": "not_understood"}
            else:
                row.updated_at = now  # tried; GET tries again after STALE_AFTER
            continue
        if row.check == "checkable":
            continue
        if (row.detail or {}).get("reason") in _FINAL_REASONS:
            continue
        status = check_rule(rule, catalog)
        if status.check != row.check or dict(status.detail) != dict(row.detail or {}):
            row.check = status.check
            row.detail = dict(status.detail)
        if status.check == "pending":
            row.updated_at = now  # checked again; GET waits STALE_AFTER
    await db.flush()

    # What the published version now puts in effect.
    if published is None:
        return []
    version, payload, gs = published
    started = await _take_effect(db, agent, gs, version_no=version.version_no, by=None)
    if started:
        from oc8.guardrails.card_rule import retire_bridges

        await retire_bridges(db, agent, payload)
    return started


async def needs_refresh(db: AsyncSession, agent: m.Agent) -> bool:
    """Whether a rule of the working copy or the published version has no
    row, or a pending one without a proposal last touched before
    `STALE_AFTER` (its background task was lost or failed)."""
    working = parse_guardrails(agent.guardrails or None, strict=False)
    published = await _published(db, agent)
    keys = {
        (r.id, rule_hash(r)) for r in [*working.rules, *(published[2].rules if published else [])]
    }
    if not keys:
        return False
    known = await stored_statuses(db, agent_id=agent.id)
    cutoff = dt.datetime.now(dt.UTC) - STALE_AFTER
    for key in keys:
        row = known.get(key)
        if row is None:
            return True
        if row.check == "pending" and row.interpretation is None and row.updated_at < cutoff:
            return True
    return False


# -- scheduling ---------------------------------------------------------------------

#: Live references to running refreshes: an unreferenced task can be
#: garbage-collected mid-flight.
_jobs: set[asyncio.Task[None]] = set()


def _finished(task: asyncio.Task[None]) -> None:
    _jobs.discard(task)
    if task.cancelled():
        logger.info("guardrails: a background status refresh was cancelled")
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("guardrails: a background status refresh failed: %s", type(exc).__name__)


def _spawn_task(job: Callable[[], Coroutine[Any, Any, None]]) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop: the rule stays pending (strict); GET re-schedules
    task = loop.create_task(job())
    _jobs.add(task)
    task.add_done_callback(_finished)


#: How a refresh is started. Swapped out in tests, where nothing runs in the
#: background unless a test runs it.
_spawn: Callable[[Callable[[], Coroutine[Any, Any, None]]], None] = _spawn_task


def schedule_refresh(
    tenant_id: uuid.UUID, agent_id: uuid.UUID, *, db: AsyncSession | None = None
) -> None:
    """Start `refresh_statuses` in the background, on a session of its own.
    With `db`, once that session commits (dropped on rollback), so the
    refresh reads what the save wrote; without it, at once. Never raises."""

    async def _job() -> None:
        from oc8.db.session import tenant_session

        # The model calls first, on sessions of their own; then one short
        # transaction writes.
        proposals = await interpret_pending(tenant_id, agent_id)
        async with tenant_session(tenant_id) as session:
            await refresh_statuses(
                session, tenant_id=tenant_id, agent_id=agent_id, proposals=proposals
            )

    if db is None:
        _spawn(_job)
        return

    from oc8.realtime.emit import publish_after_commit

    async def _after_commit() -> None:
        _spawn(_job)

    publish_after_commit(db, _after_commit)
