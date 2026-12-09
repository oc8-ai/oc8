"""The Copilot's rules: what it may propose for an agent, how a proposal is
read before the person sees it, and how a confirmed one is saved.

One model, no second write path. A Copilot rule is a `GuardrailRule`
(`RuleInput`: its JSON without `origin`/`accepted`, or only `id`, `text`
and optionally `scope`) and is saved through `guardrails.save.
save_guardrails` -- the strict parse, the checks against the agent, the
status rows, the audit and the background check `PUT /agents/{id}/
guardrails` runs.

When it is proposed (`prepare_batches`), free text goes through the instant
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

"Selbstständig" carries its suggestions. When a proposal sets that basic
setting, the rules the agent's connections propose for it
(`selbststaendig_rules`, from the manifests' `selbststaendig_suggestions`,
e.g. the email capa's free/busy-only) join the proposal as ordinary
Copilot rules, so the card lists them and the person's click keeps them;
a tool a rule already covers on exactly that scope is left to that rule.

Nothing is changed unseen: every rule a proposal removes, and the old
reading of every rule it replaces, is recorded when it is proposed
(`describe_changes`) and listed on the card ("Wird entfernt", "Ersetzt").
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
from oc8.guardrails.instant import RuleDraft, parse_instant, understood_as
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
    rule_hash,
)
from oc8.guardrails.runtime import assigned_policies
from oc8.guardrails.save import save_guardrails
from oc8.guardrails.status import MAX_INTERPRETED, check_rule, stored_statuses
from oc8.guardrails.validate import RuleRefused, check_against, parse_for_save
from oc8.runtime.fencing import one_line

#: The most rules one operation upserts or removes.
MAX_RULES: Final = 30
#: How long a proposal waits for the interpreter, all its calls together.
INTERPRET_DEADLINE_S: Final = 15.0
NOT_UNDERSTOOD: Final = "not_understood"
UNAVAILABLE: Final = "interpreter_unavailable"
#: Ids only oc8 gives: the builder's "changes stay off" rule (`system_rule`).
SYSTEM_RULE_PREFIX: Final = "oc8-system-"
#: What the Copilot is told for each refused rule: value-free, actionable.
RULE_REFUSALS: Final[dict[str, str]] = {
    "unknown_connection": "a rule names a system the agent does not have; use one it has",
    "unknown_tool": "a rule names an action its system does not offer",
    "scope_too_wide": "a rule that lets actions run on their own must name its system",
    "rule_needs_system": (
        "a rule's text could not be read; name the system it is about (scope.connection) "
        "or say it more plainly"
    ),
    "risk_not_acknowledged": (
        "a rule lets a deleting or irreversible action run on its own; propose "
        "approval instead -- only the person allows that, on the agent's page"
    ),
    "rule_uncheckable": (
        "oc8 cannot check that rule (a field or action the system does not offer); "
        "write it as text in the person's words instead"
    ),
    "invalid_rule": "a rule does not match the rule model; write it as text instead",
    "stage_not_available": "that kind of rule is not available yet; leave it out",
    "unknown_rule": "a rule to remove does not exist; use the ids agent_status lists",
    "too_many_rules": (
        f"a change holds at most {MAX_RULES} rules, including those Selbstständig "
        "proposes; split it into two changes"
    ),
    "rule_not_copilots": (
        "only rules you proposed yourself can be changed or removed; tell the person to "
        'change or remove that rule in "Was darf er?" on the agent\'s page'
    ),
}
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
        if self.id.startswith(SYSTEM_RULE_PREFIX) and not self._is_system_rule():
            # Only oc8's own "changes stay off" rule, exactly: a `never`.
            raise ValueError("a reserved rule id")
        self.rule(accepted=False)  # says something, and its scope is valid
        return self

    def _is_system_rule(self) -> bool:
        system = self.scope.connection
        return (
            system is not None
            and self.id == system_rule(system)["id"]
            and self.scope == RuleScope(connection=system, kind="change")
            and self.state == "never"
            and not self.conditions
            and self.limit is None
            and not self.yields_to_conditions
        )

    def rule(self, *, accepted: bool) -> GuardrailRule:
        return GuardrailRule.model_validate(
            {**self.model_dump(mode="json"), "origin": "copilot", "accepted": accepted}
        )


def system_rule(system: str) -> dict[str, Any]:
    """A system the department's frame does not list is an agent-exclusive
    grant: reading on, changing off until a person allows it on the agent's
    page. As a rule, since a narrowing only assigns; a `never`, so it wins
    over every other rule on that system, the Copilot's included."""
    return {
        "id": f"{SYSTEM_RULE_PREFIX}{system}-change"[:100],
        "scope": {"connection": system, "kind": "change"},
        "state": "never",
    }


def selbststaendig_rules(
    catalog: Sequence[ConnectionActions],
    *,
    taken: Sequence[GuardrailRule | RuleInput],
) -> list[RuleInput]:
    """The rules `catalog`'s connections propose for "Selbstständig"
    (`catalog.Suggestion`): one per tool, its reason as the rule's words. A
    tool a rule in `taken` already covers on exactly that scope -- or
    whose suggested id `taken` uses -- is left out: the existing rule
    stays the person's (or the proposal's) decision."""
    scopes = {(r.scope.connection, r.scope.tool) for r in taken if _tool_scope(r.scope)}
    ids = {r.id for r in taken}
    out: list[RuleInput] = []
    for conn in catalog:
        for suggestion in conn.suggestions:
            for tool in suggestion.tools:
                rule_id = f"s-{suggestion.key}-{conn.connection}-{tool}"[:100]
                if (conn.connection, tool) in scopes or rule_id in ids:
                    continue
                out.append(
                    RuleInput(
                        id=rule_id,
                        scope=RuleScope(connection=conn.connection, tool=tool),
                        state=suggestion.state,
                        text=suggestion.reason_de,
                    )
                )
                ids.add(rule_id)
    return out


def with_selbststaendig_rules(
    basic: BasicSetting | None,
    rules: Sequence[RuleInput],
    catalog: Sequence[ConnectionActions],
    *,
    held: Sequence[GuardrailRule | RuleInput] = (),
) -> list[RuleInput]:
    """`rules`, and when `basic` is "Selbstständig" the rules its connections
    propose for it (`selbststaendig_rules`) after them. Raises `RuleRefused`
    (`too_many_rules`) when they do not fit one change."""
    if basic != "selbststaendig":
        return list(rules)
    extra = selbststaendig_rules(catalog, taken=[*held, *rules])
    if len(rules) + len(extra) > MAX_RULES:
        raise RuleRefused("too_many_rules", None, str(len(rules) + len(extra)))
    return [*rules, *extra]


def _tool_scope(scope: RuleScope) -> bool:
    return (
        scope.tool is not None
        and scope.kind is None
        and not scope.except_tools
        and scope.own_action is None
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


def _unread(item: RuleInput, check: str, reason: str) -> tuple[RuleInput, dict[str, Any]]:
    """A text-only rule kept as the person's words: until it is read it
    holds its scope at approval (`evaluate`), never in effect."""
    return item.model_copy(update={"understood_as": None}), _status(
        check, reason=reason, text=item.text
    )


def _read(
    item: RuleInput, draft: RuleDraft, catalog: Sequence[ConnectionActions]
) -> tuple[RuleInput, dict[str, Any]]:
    rule = draft.rule
    read = RuleInput(
        id=item.id,
        scope=rule.scope,
        state=rule.state,
        conditions=rule.conditions,
        limit=rule.limit,
        text=item.text,
        understood_as=draft.understood_as_de,
        yields_to_conditions=rule.yields_to_conditions,
    )
    found = check_rule(read.rule(accepted=False), catalog)
    return read, _status(
        found.check,
        understoodAs={"de": draft.understood_as_de, "en": draft.understood_as_en},
        via=draft.via,
        text=item.text,
        hints=list(draft.hints),
    )


def _hint(item: RuleInput) -> RuleScope | None:
    return item.scope if item.scope != RuleScope() else None


@dataclass(frozen=True)
class RuleBatch:
    """One operation's rules and what they are read against: the catalog of
    the agent they are for and the agent whose model reads them (None: the
    platform's). A proposal reads all its batches under one budget
    (`prepare_batches`)."""

    rules: Sequence[RuleInput]
    catalog: Sequence[ConnectionActions]
    model_agent: m.Agent | None = None


async def _interpret_all(
    items: Sequence[tuple[RuleInput, RuleBatch]], *, tenant_id: uuid.UUID
) -> list[RuleDraft | str]:
    """The interpreter's reading of each text, or why there is none
    ("not_understood", "interpreter_unavailable"). At most `MAX_INTERPRETED`
    calls for the whole proposal, all at once, each on a session of its
    own -- never the caller's -- under one deadline (`INTERPRET_DEADLINE_S`);
    what is not read by then stays unread."""
    from oc8.db.session import tenant_session

    async def _one(item: RuleInput, batch: RuleBatch) -> RuleDraft:
        async with tenant_session(tenant_id) as own:
            return await interpret_rule_text(
                own,
                tenant_id=tenant_id,
                model_agent=batch.model_agent,
                text=item.text or "",
                catalog=batch.catalog,
                scope_hint=_hint(item),
            )

    tasks = [asyncio.create_task(_one(item, batch)) for item, batch in items[:MAX_INTERPRETED]]
    if tasks:
        _done, late = await asyncio.wait(tasks, timeout=INTERPRET_DEADLINE_S)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
    out: list[RuleDraft | str] = []
    for index in range(len(items)):
        slot = tasks[index] if index < len(tasks) else None
        if slot is None or slot.cancelled():
            out.append(UNAVAILABLE)
            continue
        error = slot.exception()
        if error is None:
            out.append(slot.result())
        elif isinstance(error, GuardrailNotUnderstood) and not isinstance(
            error, InterpreterUnavailable
        ):
            out.append(NOT_UNDERSTOOD)
        else:
            out.append(UNAVAILABLE)
    return out


def _parse_batch(batch: RuleBatch, internal: Sequence[str]) -> dict[int, RuleDraft | None]:
    """Each rule checked, and each text-only rule's parser reading (None:
    the parser did not read it). Raises `RuleRefused` (`index`: the rule)."""
    names = {c.connection for c in batch.catalog}
    drafts: dict[int, RuleDraft | None] = {}
    for index, item in enumerate(batch.rules):
        rule = item.rule(accepted=False)
        if rule.scope.connection is not None and rule.scope.connection not in names:
            raise RuleRefused("unknown_connection", index, rule.scope.connection)
        if is_text_only(rule):
            drafts[index] = parse_instant(
                item.text or "",
                catalog=batch.catalog,
                scope_hint=_hint(item),
                internal_domains=internal,
            )
            continue
        if too_wide(rule):
            raise RuleRefused("scope_too_wide", index, rule.id)
        try:
            parse_for_save({"rules": [rule.model_dump(mode="json")]}, stored=GuardrailSet())
            check_against(
                GuardrailSet(rules=[rule]),
                assigned=names,
                catalog=list(batch.catalog),
                locked={},
            )
        except RuleRefused as exc:
            raise RuleRefused(exc.code, index, exc.detail) from exc
        if check_rule(rule, batch.catalog).check == "uncheckable":
            raise RuleRefused("rule_uncheckable", index, rule.id)
    return drafts


def _finish_batch(
    batch: RuleBatch, drafts: Mapping[int, RuleDraft | str | None]
) -> tuple[list[RuleInput], dict[str, dict[str, Any]]]:
    out: list[RuleInput] = []
    statuses: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(batch.rules):
        if index in drafts:
            answer = drafts[index]
            if isinstance(answer, RuleDraft) and too_wide(answer.rule):
                answer = NOT_UNDERSTOOD
            if not isinstance(answer, RuleDraft):
                if item.scope.connection is None:
                    raise RuleRefused("rule_needs_system", index, item.id)
                check = "pending" if answer == UNAVAILABLE else "uncheckable"
                read, found = _unread(item, check, str(answer or NOT_UNDERSTOOD))
            else:
                read, found = _read(item, answer, batch.catalog)
        else:
            rule = item.rule(accepted=False)
            checked = check_rule(rule, batch.catalog)
            de, en = understood_as(rule, batch.catalog)
            read = item.model_copy(update={"understood_as": de})
            found = _status(
                checked.check, understoodAs={"de": de, "en": en}, via="copilot", text=item.text
            )
        out.append(read)
        statuses[item.id] = found
    return out, statuses


class BatchRefused(RuleRefused):
    """A rule of one batch refused: `batch` names which (`index` the rule)."""

    def __init__(self, exc: RuleRefused, batch: int) -> None:
        super().__init__(exc.code, exc.index, exc.detail)
        self.batch = batch


async def prepare_batches(
    batches: Sequence[RuleBatch], *, tenant_id: uuid.UUID, internal: Sequence[str]
) -> list[tuple[list[RuleInput], dict[str, dict[str, Any]]]]:
    """Each batch's rules as the card shows them and apply saves them, and
    each one's status by id (module docstring), read under ONE interpreter
    budget for all of them: every rule is checked and parsed first, then the
    texts nobody read yet go to the interpreter together (`_interpret_all`),
    then each batch is finished. Raises `BatchRefused` for a rule the Copilot
    may not propose -- among them text on no system nobody could read
    (`rule_needs_system`): unread, it would hold every action at approval."""
    parsed: list[dict[int, RuleDraft | None]] = []
    for at, batch in enumerate(batches):
        try:
            parsed.append(_parse_batch(batch, internal))
        except RuleRefused as exc:
            raise BatchRefused(exc, at) from exc
    unread = [
        (at, index)
        for at, drafts in enumerate(parsed)
        for index, draft in drafts.items()
        if draft is None
    ]
    answers = await _interpret_all(
        [(batches[at].rules[index], batches[at]) for at, index in unread], tenant_id=tenant_id
    )
    read: list[dict[int, RuleDraft | str | None]] = [dict(d) for d in parsed]
    for (at, index), answer in zip(unread, answers, strict=True):
        read[at][index] = answer
    out: list[tuple[list[RuleInput], dict[str, dict[str, Any]]]] = []
    for at, batch in enumerate(batches):
        try:
            out.append(_finish_batch(batch, read[at]))
        except RuleRefused as exc:
            raise BatchRefused(exc, at) from exc
    return out


def mark_overridden(
    rules: Sequence[RuleInput | GuardrailRule],
    statuses: dict[str, dict[str, Any]],
    catalog: Sequence[ConnectionActions],
) -> None:
    """A proposed rule that would let a system's changes run where oc8's
    "changes stay off" rule (`system_rule`) says `never` -- proposed with it
    or already stored -- shows as overridden, not ✅: the `never` wins.
    `rules`: the proposed rules and the agent's stored ones."""
    off = {
        rule.scope.connection
        for rule in rules
        if rule.id.startswith(SYSTEM_RULE_PREFIX) and rule.scope.connection
    }
    reads = {(c.connection, a.tool) for c in catalog for a in c.actions if a.right == "read"}
    for rule in rules:
        if (
            rule.scope.connection in off
            and not rule.id.startswith(SYSTEM_RULE_PREFIX)
            and rule.state != "never"
            and rule.scope.kind != "read"
            and (rule.scope.connection, rule.scope.tool) not in reads
            and rule.id in statuses
        ):
            statuses[rule.id] = {**statuses[rule.id], "overridden": True}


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
        if held.origin != _COPILOTS or rule_id.startswith(SYSTEM_RULE_PREFIX):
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
        if held.origin != _COPILOTS or rule_id.startswith(SYSTEM_RULE_PREFIX):
            # oc8's own system rule is not the Copilot's to drop either.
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
                "overridden": found.get("overridden") is True,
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
                "overridden": False,
            }
        )
    return out


async def copilot_rule_lines(db: AsyncSession, agent: m.Agent) -> list[str]:
    """The agent's rules the Copilot wrote -- `origin="copilot"` only, never
    a person's, migrated, card or admin rule -- as `- id | status | reading`,
    so a later conversation changes its own rule by id instead of stacking
    a second one. oc8's own system rules follow under "set by oc8", without
    ids: nobody changes or removes them here."""
    from oc8.guardrails.status import agent_catalog

    gs = parse_guardrails(agent.guardrails or None, strict=False)
    own = [rule for rule in gs.rules if rule.origin == _COPILOTS]
    if not own:
        return []
    catalog = await agent_catalog(db, agent)
    rows = await stored_statuses(db, agent_id=agent.id)

    def _said(rule: GuardrailRule) -> str:
        said = reading(rule, catalog)["understoodAs"]
        return one_line(said["en"] if said else (rule.text or ""), 200)

    lines: list[str] = []
    system: list[str] = []
    for rule in own:
        if rule.id.startswith(SYSTEM_RULE_PREFIX):
            system.append(f"  {_said(rule)}")
            continue
        row = rows.get((rule.id, rule_hash(rule)))
        check = row.check if row else "pending"
        lines.append(f"- {one_line(rule.id, 100)} | {check} | {_said(rule)}")
    if system:
        lines.append("Rules set by oc8 (von oc8 festgelegt; not yours to change):")
        lines += system
    return lines
