"""The Copilot's rules: what it may propose for an agent, how a proposal is
read before the person sees it, and how a confirmed one is saved.

One model, no second write path. A Copilot rule is a `GuardrailRule`
(`RuleInput`: its JSON without `origin`/`accepted`, or only `id`, `text`
and optionally `scope`) and is saved through `guardrails.save.
save_guardrails` -- the strict parse, the checks against the agent, the
status rows, the audit and the background check `PUT /agents/{id}/
guardrails` runs.

When it is proposed (`prepare_rules`), free text goes through the instant
parser (`guardrails.instant.parse_instant`) and then the interpreter
(`copilot.guardrail_interpret.interpret_rule_text`), exactly as in the
rule editor: the Copilot never turns its own guess into a rule past the
parser's safety. Text neither reads stays text-only (⚠️, it never takes
effect). A structured rule must pass the strict parse and `status.
check_rule`. Each rule's status (⏳ / ✅ / ⚠️) and its "Verstanden als …",
worded from the rule itself, are recorded for the proposal card.

When it is applied -- the person's one click on the card is their
acceptance; nothing applies a proposal without it -- each rule is saved
with `origin="copilot"` and `accepted=True`.

Never wider, never the admin's. A rule without a connection that would let
anything run on its own is refused (`scope_too_wide`); a connection must
be one the agent has (`unknown_connection`). The Copilot may not
acknowledge a risk (only the agent's page warns and asks), nor change or
remove any rule it did not write itself (`origin="copilot"`): a person's,
a migrated, an approval card's or the admin's rule is refused
(`rule_not_copilots`) and the person changes it in "Was darf er?". The
admin's locked rows stay as they are (`validate.validate_for_agent`).

Nothing is changed unseen: every rule a proposal removes, and the old
reading of every rule it replaces, is recorded when it is proposed
(`describe_changes`) and listed on the card ("Wird entfernt", "Ersetzt").
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.copilot.guardrail_interpret import (
    GuardrailNotUnderstood,
    InterpreterUnavailable,
    interpret_rule_text,
)
from oc8.guardrails.catalog import ConnectionActions, action_catalog
from oc8.guardrails.instant import parse_instant, understood_as
from oc8.guardrails.model import (
    BasicSetting,
    GuardrailRule,
    GuardrailSet,
    RuleCondition,
    RuleLimit,
    RuleScope,
    State,
    is_text_only,
    parse_guardrails,
)
from oc8.guardrails.runtime import assigned_policies
from oc8.guardrails.save import save_guardrails
from oc8.guardrails.status import check_rule
from oc8.guardrails.validate import RuleRefused, parse_for_save

#: The most rules one operation upserts or removes.
MAX_RULES: Final = 30
#: The only origin whose rules the Copilot may change or remove.
_COPILOTS: Final = "copilot"
#: The proposal result key holding each rule's status, by rule id.
STATUSES_KEY: Final = "ruleStatuses"
#: The proposal result key holding the rules a proposal removes, as read.
REMOVALS_KEY: Final = "ruleRemovals"


class RuleInput(BaseModel):
    """A rule as the Copilot proposes it: a `GuardrailRule` without
    `origin` and `accepted`, or only its `id`, `text` and optionally
    `scope`. `understood_as` is always worded again from the rule."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=100)
    scope: RuleScope = Field(default_factory=RuleScope)
    state: State | None = None
    conditions: list[RuleCondition] = Field(default_factory=list, max_length=20)
    limit: RuleLimit | None = None
    text: str | None = Field(default=None, max_length=1000)
    understood_as: str | None = Field(default=None, max_length=2000)
    risk_acknowledged: bool = False
    yields_to_conditions: bool = False

    @model_validator(mode="after")
    def _a_rule(self) -> RuleInput:
        if self.risk_acknowledged:
            # A person acknowledges a risk on the agent's page, after its warning.
            raise ValueError("the Copilot cannot acknowledge a risk")
        self.rule(accepted=False)  # says something, and its scope is valid
        return self

    def rule(self, *, accepted: bool) -> GuardrailRule:
        return GuardrailRule.model_validate(
            {**self.model_dump(mode="json"), "origin": "copilot", "accepted": accepted}
        )


class RulesInput(BaseModel):
    """`agent.create`'s rules: its basic setting and its rules, over the
    rules it starts from."""

    model_config = ConfigDict(extra="forbid")

    basic: BasicSetting | None = None
    rules: list[RuleInput] = Field(default_factory=list, max_length=MAX_RULES)


def distinct_ids(rules: Sequence[RuleInput]) -> None:
    """Raises ValueError when two rules share an id."""
    ids = [r.id for r in rules]
    if len(ids) != len(set(ids)):
        raise ValueError("two rules share an id")


def too_wide(rule: GuardrailRule) -> bool:
    """A rule on no connection that would let something run on its own."""
    return rule.scope.connection is None and (
        rule.state == "auto" or any(c.then == "auto" for c in rule.conditions)
    )


async def catalog_for(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
) -> list[ConnectionActions]:
    """The actions of the connections an agent with `frame` and `narrowing`
    has."""
    connections = sorted(k for k, p in assigned_policies(frame, narrowing).items() if p.enabled)
    return await action_catalog(db, tenant_id=tenant_id, connections=connections)


def _status(check: str, **detail: Any) -> dict[str, Any]:
    return {"check": check, **detail}


async def _read_text(
    db: AsyncSession,
    item: RuleInput,
    *,
    tenant_id: uuid.UUID,
    model_agent: m.Agent | None,
    catalog: Sequence[ConnectionActions],
    internal: Sequence[str],
) -> tuple[RuleInput, dict[str, Any]]:
    """A text-only rule read by the parser, else the interpreter; kept as
    text when neither reads it, or when what they read is wider than the
    Copilot may propose."""
    text = item.text or ""
    hint = item.scope if item.scope != RuleScope() else None
    draft = parse_instant(text, catalog=catalog, scope_hint=hint, internal_domains=internal)
    if draft is None:
        try:
            draft = await interpret_rule_text(
                db,
                tenant_id=tenant_id,
                model_agent=model_agent,
                text=text,
                catalog=catalog,
                scope_hint=hint,
            )
        except InterpreterUnavailable:
            # Not read yet: it stays text-only (strict) and is read again
            # in the background once saved.
            return item.model_copy(update={"understood_as": None}), _status(
                "pending", reason="interpreter_unavailable", text=text
            )
        except GuardrailNotUnderstood:
            draft = None
    if draft is None or too_wide(draft.rule):
        return item.model_copy(update={"understood_as": None}), _status(
            "uncheckable", reason="not_understood", text=text
        )
    rule = draft.rule
    read = RuleInput(
        id=item.id,
        scope=rule.scope,
        state=rule.state,
        conditions=rule.conditions,
        limit=rule.limit,
        text=text,
        understood_as=draft.understood_as_de,
        yields_to_conditions=rule.yields_to_conditions,
    )
    found = check_rule(read.rule(accepted=False), catalog)
    return read, _status(
        found.check,
        understoodAs={"de": draft.understood_as_de, "en": draft.understood_as_en},
        via=draft.via,
        text=text,
        hints=list(draft.hints),
    )


async def prepare_rules(
    db: AsyncSession,
    rules: Sequence[RuleInput],
    *,
    tenant_id: uuid.UUID,
    model_agent: m.Agent | None,
    catalog: Sequence[ConnectionActions],
    internal: Sequence[str],
) -> tuple[list[RuleInput], dict[str, dict[str, Any]]]:
    """The rules as the card shows them and apply saves them, and each
    one's status by id (module docstring). Raises `RuleRefused` (`index`:
    the rule) for a structured rule the Copilot may not propose."""
    names = {c.connection for c in catalog}
    out: list[RuleInput] = []
    statuses: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(rules):
        rule = item.rule(accepted=False)
        if rule.scope.connection is not None and rule.scope.connection not in names:
            raise RuleRefused("unknown_connection", index, rule.scope.connection)
        if is_text_only(rule):
            read, found = await _read_text(
                db,
                item,
                tenant_id=tenant_id,
                model_agent=model_agent,
                catalog=catalog,
                internal=internal,
            )
            out.append(read)
            statuses[item.id] = found
            continue
        if too_wide(rule):
            raise RuleRefused("scope_too_wide", index, rule.id)
        try:
            parse_for_save({"rules": [rule.model_dump(mode="json")]}, stored=GuardrailSet())
        except RuleRefused as exc:
            raise RuleRefused(exc.code, index, exc.detail) from exc
        checked = check_rule(rule, catalog)
        if checked.check == "uncheckable":
            raise RuleRefused("rule_uncheckable", index, str(checked.detail.get("reason", "")))
        de, en = understood_as(rule, catalog)
        out.append(item.model_copy(update={"understood_as": de}))
        statuses[item.id] = _status(
            checked.check, understoodAs={"de": de, "en": en}, via="copilot", text=item.text
        )
    return out, statuses


def reading(rule: GuardrailRule, catalog: Sequence[ConnectionActions]) -> dict[str, Any]:
    """How a stored rule reads, for the card: its text and what it does,
    worded from the rule itself."""
    said: dict[str, str] | None = None
    if not is_text_only(rule):
        de, en = understood_as(rule, catalog)
        said = {"de": de, "en": en}
    return {"text": rule.text, "understoodAs": said}


def describe_changes(
    stored: GuardrailSet,
    *,
    upsert: Sequence[str],
    remove: Sequence[str],
    catalog: Sequence[ConnectionActions],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """What a change does to the rules the agent has, for the card: the old
    reading of each upserted rule it replaces, by id, and each rule it
    removes. Raises `RuleRefused` for a rule the Copilot may not touch
    (`rule_not_copilots`) or a removed id the agent does not have."""
    by_id = {r.id: r for r in stored.rules}
    replaces: dict[str, dict[str, Any]] = {}
    for index, rule_id in enumerate(upsert):
        held = by_id.get(rule_id)
        if held is None:
            continue
        if held.origin != _COPILOTS:
            raise RuleRefused("rule_not_copilots", index, rule_id)
        replaces[rule_id] = reading(held, catalog)
    removed: list[dict[str, Any]] = []
    for rule_id in remove:
        held = by_id.get(rule_id)
        if held is None:
            raise RuleRefused("unknown_rule", None, rule_id)
        if held.origin != _COPILOTS:
            raise RuleRefused("rule_not_copilots", None, rule_id)
        removed.append(
            {
                "id": held.id,
                "connection": held.scope.connection,
                "tool": held.scope.tool,
                "kind": held.scope.kind,
                "state": held.state,
                **reading(held, catalog),
            }
        )
    return replaces, removed


async def apply_rules(
    db: AsyncSession,
    agent: m.Agent,
    *,
    basic: BasicSetting | None,
    upsert: Sequence[RuleInput],
    remove: Sequence[str],
    actor_member_id: uuid.UUID | None,
) -> GuardrailSet:
    """The confirmed change saved on `agent`'s working copy: each upserted
    rule replaces the rule of its id or is added, accepted and from the
    Copilot; each removed id must exist. Raises `RuleRefused` and writes
    nothing then."""
    before = parse_guardrails(agent.guardrails or None, strict=False)
    if before.broken:
        # Editing a set that does not read would drop what it holds.
        raise RuleRefused("invalid_rule", None, "the stored rules do not read")
    rules = list(before.rules)
    by_id = {r.id: r for r in rules}
    upserted = {item.id for item in upsert}
    for rule_id in remove:
        held = by_id.get(rule_id)
        if held is None or rule_id in upserted:
            raise RuleRefused("unknown_rule", None, rule_id)
        if held.origin != _COPILOTS:
            raise RuleRefused("rule_not_copilots", None, rule_id)
    rules = [r for r in rules if r.id not in set(remove)]
    for index, item in enumerate(upsert):
        rule = item.rule(accepted=True)
        if too_wide(rule):
            raise RuleRefused("scope_too_wide", index, rule.id)
        held = by_id.get(rule.id)
        if held is not None and held.origin != _COPILOTS:
            raise RuleRefused("rule_not_copilots", index, rule.id)
        at = next((i for i, r in enumerate(rules) if r.id == rule.id), None)
        if at is None:
            rules.append(rule)
        else:
            rules[at] = rule
    raw = {
        "schema_version": 1,
        "basic": basic if basic is not None else before.basic,
        "rules": [r.model_dump(mode="json") for r in rules],
    }
    return await save_guardrails(
        db,
        agent,
        raw,
        actor_type="operator",
        actor_id=actor_member_id,
        by="copilot",
        principal=None,
        via="copilot",
    )


def rule_cards(
    rules: Sequence[RuleInput], statuses: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """Each proposed rule as the card shows it (`BuilderRuleDTO`'s fields):
    its scope and state, its text, its status and "Verstanden als …". A
    rule without a recorded status is pending."""
    out: list[dict[str, Any]] = []
    for rule in rules:
        raw = (statuses or {}).get(rule.id)
        found = raw if isinstance(raw, Mapping) else {}
        said = found.get("understoodAs")
        understood = (
            {k: str(v) for k, v in said.items() if k in ("de", "en")}
            if isinstance(said, Mapping)
            else None
        )
        check = found.get("check")
        reason = found.get("reason")
        old = found.get("replaces")
        out.append(
            {
                "id": rule.id,
                "connection": rule.scope.connection,
                "tool": rule.scope.tool,
                "kind": rule.scope.kind,
                "state": rule.state,
                "text": rule.text,
                "understood_as": understood,
                "check": check if check in ("pending", "checkable", "uncheckable") else "pending",
                "reason": reason if isinstance(reason, str) else None,
                "replaces": _old_reading(old),
            }
        )
    return out


def _said(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    return {k: str(v) for k, v in value.items() if k in ("de", "en")}


def _old_reading(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    text = value.get("text")
    return {
        "text": text if isinstance(text, str) else None,
        "understood_as": _said(value.get("understoodAs")),
    }


def removal_cards(removals: Any, ids: Sequence[str]) -> list[dict[str, Any]]:
    """The rules a change removes (`ids`), as recorded when it was proposed
    (`describe_changes`), for the card's "Wird entfernt". A removed id
    without a record still shows, by its id."""
    recorded = {
        r.get("id"): r
        for r in (removals if isinstance(removals, list) else [])
        if isinstance(r, Mapping)
    }
    out: list[dict[str, Any]] = []
    for rule_id in ids:
        r = recorded.get(rule_id, {})
        text = r.get("text")
        out.append(
            {
                "id": rule_id,
                "connection": r.get("connection"),
                "tool": r.get("tool"),
                "kind": r.get("kind"),
                "state": r.get("state"),
                "text": text if isinstance(text, str) else None,
                "understood_as": _said(r.get("understoodAs")),
                "check": "checkable",
                "reason": None,
                "replaces": None,
            }
        )
    return out
