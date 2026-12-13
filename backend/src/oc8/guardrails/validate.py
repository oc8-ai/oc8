"""Checks a rule set must pass before it is saved on an agent.

Shared by `PUT /agents/{id}/guardrails` and the Copilot. Two steps:

1. `parse_for_save` -- the strict parse, rule by rule, so a refusal names
   the rule (`invalid_rule`; `unknown_own_action` when a rule's own action
   is not one of the set's, or the rule's connection or tool is not the own
   action's). The own actions are part of the envelope: an invalid one, an
   id that does not pin its signature or a duplicate id refuses the set as a
   whole (`invalid_rule`, no index). A rule that would fail
   only the strict value check but is unchanged from the stored working
   copy (same id and `rule_hash`) is accepted: migration 0164 wrote some old
   conditions as always doubt, and those must not block an unrelated save.
   Such a rule "needs re-confirm" (`needs_reconfirm`); a new or changed
   rule is parsed strictly, and may not claim the origin `migrated`,
   `approval_card` or `learned`, which only the migration, the approval card
   and an accepted suggestion write.
2. `validate_for_agent` -- against the agent: every connection a rule
   names is assigned to it (`unknown_connection`; a stored rule kept
   unchanged is exempt, so the department's "off" rule never blocks a
   save), every tool is one the
   catalog lists when it knows the connection (`unknown_tool`), an action
   row that lets a delete or irreversible action run on its own carries the
   acknowledged risk (`risk_not_acknowledged`), and the admin's migrated
   rules (`catalog.admin_rule_ids`) stay as they are (`admin_rule_locked`).
   Each own action is checked like a tool row: its connection is assigned
   (`unknown_connection`; an own action already stored is exempt, like a
   stored rule) and its tool is one the catalog lists (`unknown_tool`); a
   rule on an own action names the own action's connection and tool, so the
   rule's own checks cover its risk.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.guardrails.catalog import ConnectionActions, action_catalog, admin_rule_ids
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    own_action_problems,
    parse_guardrails,
    rule_hash,
    rule_misfits,
)
from oc8.guardrails.runtime import assigned_policies

#: Origins only migration 0164 (`migrated`), the approval card
#: (`approval_card`) and an accepted suggestion (`learned`) write;
#: a save keeps such a rule unchanged or not at all.
_RESERVED_ORIGINS: frozenset[str] = frozenset({"migrated", "approval_card", "learned"})


class RuleRefused(ValueError):
    """A rule set refused on save: `code` names why, `index` the rule (None:
    the set as a whole)."""

    def __init__(self, code: str, index: int | None = None, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.index = index
        self.detail = detail


def needs_reconfirm(rule: GuardrailRule) -> bool:
    """Whether a stored rule would fail the strict parse (a condition
    migrated as always doubt): shown with ⚠️ until someone edits it."""
    return bool(rule_misfits(rule))


def parse_for_save(raw: Any, *, stored: GuardrailSet) -> GuardrailSet:
    """The submitted set, parsed strictly rule by rule; see the module
    docstring. Raises `RuleRefused`."""
    if not isinstance(raw, Mapping):
        raise RuleRefused("invalid_rule", None, "a guardrail set is an object")
    envelope = {k: v for k, v in raw.items() if k != "rules"}
    if "broken" in envelope:
        raise RuleRefused("invalid_rule", None, "broken is not a stored property")
    try:
        parsed = GuardrailSet.model_validate(envelope)
    except ValidationError as exc:
        raise RuleRefused("invalid_rule", None, str(exc)) from exc
    items = raw.get("rules", [])
    if not isinstance(items, list):
        raise RuleRefused("invalid_rule", None, "rules is a list")
    unchanged = {(r.id, rule_hash(r)) for r in stored.rules}
    stored_by_id = {r.id: r for r in stored.rules}
    rules: list[GuardrailRule] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        try:
            rule = GuardrailRule.model_validate(item)
        except ValidationError as exc:
            raise RuleRefused("invalid_rule", index, str(exc)) from exc
        dangling = own_action_problems(parsed.model_copy(update={"rules": [rule]}))
        if dangling:
            raise RuleRefused("unknown_own_action", index, "; ".join(dangling))
        problems = rule_misfits(rule)
        if problems and (rule.id, rule_hash(rule)) not in unchanged:
            raise RuleRefused("invalid_rule", index, "; ".join(problems))
        if rule.origin in _RESERVED_ORIGINS and stored_by_id.get(rule.id) != rule:
            raise RuleRefused(
                "invalid_rule", index, f"origin {rule.origin!r} is not written by a save"
            )
        if rule.id in seen:
            raise RuleRefused("invalid_rule", index, f"duplicate rule id {rule.id!r}")
        seen.add(rule.id)
        rules.append(rule)
    return parsed.model_copy(update={"rules": rules})


def _named_tools(rule: GuardrailRule) -> list[str]:
    tools = [rule.scope.tool] if rule.scope.tool else []
    tools += rule.scope.except_tools
    if rule.limit is not None and rule.limit.tools:
        tools += rule.limit.tools
    return tools


def _lets_run(rule: GuardrailRule) -> bool:
    return rule.state == "auto" or any(c.then == "auto" for c in rule.conditions)


def check_against(
    gs: GuardrailSet,
    *,
    assigned: set[str],
    catalog: list[ConnectionActions],
    locked: Mapping[str, str],
    unchanged: frozenset[tuple[str, str]] = frozenset(),
    stored_own_actions: frozenset[str] = frozenset(),
) -> None:
    """`validate_for_agent`'s checks, pure: `assigned` the agent's
    connections, `locked` the admin rules' id -> hash, `unchanged` the
    (id, hash) of the stored rules, `stored_own_actions` the ids of the
    stored own actions. Raises `RuleRefused`."""
    known = {c.connection: {a.tool: a for a in c.actions} for c in catalog if c.actions}
    for index, rule in enumerate(gs.rules):
        conn = rule.scope.connection
        # A stored rule kept as it is may name a connection the agent does
        # not have: the department's "off" (hire, 0164) is such a `never`.
        if (
            conn is not None
            and conn not in assigned
            and (rule.id, rule_hash(rule)) not in unchanged
        ):
            raise RuleRefused("unknown_connection", index, conn)
        actions = known.get(conn or "")
        if actions is not None:
            for tool in _named_tools(rule):
                if tool not in actions:
                    raise RuleRefused("unknown_tool", index, tool)
            entry = actions.get(rule.scope.tool or "")
            if (
                entry is not None
                and entry.tier in ("destructive", "irreversible")
                and _lets_run(rule)
                and not rule.risk_acknowledged
            ):
                raise RuleRefused("risk_not_acknowledged", index, entry.tool)
    for action in gs.own_actions:
        # Ids pin the signature, so a stored id is the same own action.
        if action.connection not in assigned and action.id not in stored_own_actions:
            raise RuleRefused("unknown_connection", None, action.connection)
        actions = known.get(action.connection)
        if actions is not None and action.tool not in actions:
            raise RuleRefused("unknown_tool", None, action.tool)
    submitted = {rule.id: rule_hash(rule) for rule in gs.rules}
    for rule_id, digest in sorted(locked.items()):
        if submitted.get(rule_id) != digest:
            at = next((i for i, r in enumerate(gs.rules) if r.id == rule_id), None)
            raise RuleRefused("admin_rule_locked", at, rule_id)


async def validate_for_agent(db: AsyncSession, agent: m.Agent, gs: GuardrailSet) -> None:
    """Check `gs` against `agent` (its working copy as stored); see the
    module docstring. Raises `RuleRefused`."""
    dept = await db.get(m.Department, agent.department_id)
    frame = dict(dept.frame or {}) if dept is not None else {}
    narrowing = agent.narrowing if isinstance(agent.narrowing, dict) else {}
    assigned = {k for k, p in assigned_policies(frame, narrowing).items() if p.enabled}
    named = sorted(
        (
            {r.scope.connection for r in gs.rules if r.scope.connection}
            | {a.connection for a in gs.own_actions}
        )
        & assigned
    )
    catalog = await action_catalog(db, tenant_id=agent.tenant_id, connections=named)
    stored = parse_guardrails(agent.guardrails or None, strict=False)
    locked_ids = admin_rule_ids(stored, frame)
    locked = {r.id: rule_hash(r) for r in stored.rules if r.id in locked_ids}
    check_against(
        gs,
        assigned=assigned,
        catalog=catalog,
        locked=locked,
        unchanged=frozenset((r.id, rule_hash(r)) for r in stored.rules),
        stored_own_actions=frozenset(a.id for a in stored.own_actions),
    )
