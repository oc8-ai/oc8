"""Check statuses of an agent's rules (`agent_guardrail_rule_status`):
⏳ `pending`, ✅ `checkable`, ⚠️ `uncheckable`. A rule takes effect only
when it is accepted and `checkable` for its hash (`evaluate.in_effect`);
until then it counts strictly. Status is not content: the confirmation
grant never reads it (`tightening`, ruling I2).

`check_rule` is the check, deterministic and without a model. A rule is
`uncheckable` (`detail.reason`) when:

- it is scoped to an own action (`scope.own_action`) and that own action
  does not check out (`own_actions.check`: `unknown_tool`,
  `match_not_in_schema`; `pending` while its tool's listing is unknown);
  `unknown_own_action` when no version given holds it (or it names another
  connection or tool than the rule); `limit_scope_unsupported` when such a
  rule has a limit (`evaluate.limits_for` never counts it). A rule on an
  own action that checks out is checked further like one on its tool, and
  its "So prüft oc8 das" starts with how the own action is recognised;
- `stage_not_available`: only on a row stored before own actions could be
  checked; the next refresh checks it again;
- `record_scope_unsupported`: it compares a record field (`source
  "record"`) on anything but one tool or one own action;
- `recipients_scope_unsupported`: it compares every recipient (`source
  "recipients"`) on anything but one tool of a connection (a kind with it
  and an own action are fine: still that one tool's calls);
- `recipients_undeclared`: such a condition would loosen the rule, on a
  tool whose capa does not declare its recipient paths, or on a generic
  connection (`ConnectionActions.recipient_fields`). Every call there is
  doubt, which never loosens, so the rule could never take effect (ruling
  R1). A tightening one is `checkable` there: doubt holds, as it says.
  On a tool declared without recipients (`[]`), and on an undeclared read
  (which a recipients condition never applies to, ruling R1c), the field
  is not offered (`field_not_offered`) either way;
- `read_tool_not_offered`: a record condition's `check_path.read_tool` is
  not an action of the same connection with tier and right `read`;
- `read_tool_not_declared`: on a connection a capa created, the read tool
  is not the one its `record_lookup` seam declares, or the capa declares
  none (`record_source.seam_problem`; on a generic connection the admin's
  `read` scope stays the proof); `check_path_not_declared` when the check
  path's `id_arg` or `response_id` is not the seam's, it reads arguments
  the seam does not declare (`from_call` beyond the id and the entity,
  `fixed` beyond the entity and the field list), or its record id is not
  one of the call's own id fields (`focus_spec.id_fields`);
- `record_path_mismatch`: its `field` and `response_id` are not in the same
  object of the response (the id proves which record the field is from);
- `check_path_unguarded`: a `fixed` read argument the acting tool takes
  too (the entity a generic tool acts on) has no `call_guard` with the same
  value, so a call on another entity would read this one's record; on a
  capa connection also when the seam's entity argument is neither taken
  from the call's entity field (`focus_spec.entity_field`) nor fixed with a
  guard of the same value on that field, whatever the two are called;
- `unknown_tool`: it names a connection the agent's catalog does not
  hold, or a tool its connection does not offer (scope, `except_tools` or
  the limit's tools);
- `limit_scope_unsupported`: it has a limit on a kind or on every action;
- `kind_not_of_tool`: it names an action and a kind that action is not of, so
  no call could ever be meant (`evaluate.rule_applies`);
- `field_not_offered`: **any** condition's field is not one the scope
  offers with that type (`catalog.scope_fields`) -- a capa key the
  connection's capa does not declare, the amount on a connection without a
  value spec, an argument the action does not take (a check path's
  `from_call` and `call_guard` paths included: their first segment must be
  an argument of the acting tool's input schema, `ActionEntry.input_schema`;
  a listed schema without readable `properties` declares none);
- `test_failed`: its record conditions failed their real-example test
  (`detail.failure`: `no_example`, `entity_from_call` -- the check path
  reads the entity each call names and the person named none for the test
  (`retest`'s `entity`), so no example record can be chosen --,
  `missing`, `type`, `ambiguous`,
  `id_mismatch`, `refused`, `personal_login` -- the agent acts with each
  person's own login, so there is no one login to test with --,
  `no_data_access` -- whoever saved the rule or asked for the test may not
  see the record --, or
  `incomplete` for a pass whose evidence does
  not name exactly the rule's record conditions). Final until the rule is
  edited or `retest`.

A rule is `pending` while the catalog is not known: none at all, or a
connection in scope without actions (`detail.reason` `catalog_unknown`) --
never `checkable` on a guess. A text-only rule is `pending` (nothing to
check yet), and so is a rule
whose only missing fields are arguments of a connection whose tool listing
this process does not hold (`schema_known` false, `detail.reason`
`schema_unknown`): the listing is per process, so a later refresh decides.
So is a record rule whose acting tool has no listed input schema. A record
rule that passes all of this is `pending` (`test_pending`) until a test on
a real record passes (step 2b).
Anything else is `checkable`, with `detail.how` / `detail.how_en` ("So
prüft oc8 das").
An `uncheckable` rule means its action always needs approval. Every check
here is given the own actions of the working copy and of the published
version, each id once (an id pins one signature).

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
   timeout or a failed call leaves it `pending`, which counts strictly, and
   so does text read onto an own action whose tool listing this process
   does not hold yet (`instant.waits_for_listing`): it is read again;
2. every rule not yet `checkable` is checked against the agent's
   connections (a `checkable` row keeps its verdict: the hash pins it); a
   row that stays `pending` is touched, so `GET` waits `STALE_AFTER`
   before it schedules again;
2b. a record rule waiting for its test (`test_pending`) is tested on a real
   record (`pending_probe`, at most `MAX_TESTED` per run, each on a session
   of its own and never inside the refresh's write transaction; the test
   reads through `setup_read`, for the person who saved the rule or asked
   for the retest: `ASKED_BY`). A pass makes it `checkable` and stores the
   evidence in the row's `check_path` (`{"conditions": [...]}`: per record
   condition the read tool, the example's id, the compared value
   and when -- nothing else of the record); a structural failure makes it
   `uncheckable` (`test_failed`); anything else (a timeout, an unreachable
   system, no answer) leaves it `pending` for the next refresh. Each
   decided test is audited (`agent.guardrail_rule.tested`: who asked for
   it, the field, the read tool and the outcome; not the example's id, not
   the compared value). `retest` puts a rule back to
   `test_pending`, optionally with the person's example id (on the row,
   never in the rule). Editing the rule is a new hash, so a new row and a
   new test: no evidence carries over;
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
import math
import uuid
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit import append_event
from oc8.guardrails.catalog import (
    ActionEntry,
    ConnectionActions,
    FieldOption,
    scope_actions,
    scope_fields,
)
from oc8.guardrails.evaluate import condition_loosens
from oc8.guardrails.facts import VALUE_EUR, field_key
from oc8.guardrails.lookup import TESTED_ENTITIES, entity_from_call
from oc8.guardrails.model import (
    CheckPath,
    GuardrailRule,
    GuardrailSet,
    OwnAction,
    RuleCondition,
    RuleScope,
    RuleStatus,
    is_text_only,
    parse_guardrails,
    rule_hash,
)
from oc8.guardrails.own_actions import check as own_action_check
from oc8.guardrails.recipients import is_recipient_name
from oc8.guardrails.record_source import probe_check_path, seam_problem, usable_entity
from oc8.guardrails.setup_read import NO_DATA_ACCESS

if TYPE_CHECKING:
    from oc8.guardrails.instant import RuleDraft

logger = logging.getLogger(__name__)

#: A pending row older than this, with no proposal, is re-scheduled by GET.
STALE_AFTER: Final = dt.timedelta(seconds=60)

#: Verdicts a re-check never revisits. A `stage_not_available` row (stored
#: before own actions could be checked) is not one: it is checked again.
_FINAL_REASONS: frozenset[str] = frozenset({"not_understood", "test_failed"})

TOOK_EFFECT = "agent.guardrail_rule.took_effect"
TESTED = "agent.guardrail_rule.tested"


# -- the check ----------------------------------------------------------------------


def _own_action_scoped(rule: GuardrailRule) -> bool:
    return rule.scope.own_action is not None


def _record_conditions(rule: GuardrailRule) -> list[RuleCondition]:
    return [c for c in rule.conditions if c.field.source == "record"]


def _how(option: FieldOption, paths: Sequence[str] = ()) -> tuple[str, str]:
    """ "So prüft oc8 das" for a field; `paths`: a recipients field's
    declared argument paths."""
    if option.ref.source == "recipients":
        return _how_recipients(paths)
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


def _field_word(path: str) -> str:
    """A declared path as a person reads it: its last recipient-named
    segment (`message.toRecipients.emailAddress.address` -> `toRecipients`),
    else its last segment."""
    segments = path.split(".")
    named = [s for s in segments if is_recipient_name(s)]
    return named[-1] if named else segments[-1]


def _how_recipients(paths: Sequence[str]) -> tuple[str, str]:
    """Every recipient: which declared fields are read, and that addresses
    in free text are no recipients (ruling R1b), while one anywhere else
    makes the call unclear (`recipients.recipient_read`)."""
    read = ", ".join(dict.fromkeys(_field_word(p) for p in paths))
    return (
        "Jeder Empfänger aus dem Aufruf (An, Cc, Bcc), jede Adresse einzeln"
        + (f", gelesen aus: {read}" if read else "")
        + ". Adressen in Text oder Betreff zählen nicht als Empfänger; eine Adresse in "
        "einem anderen Feld macht den Aufruf unklar",
        "Every recipient of the call (to, cc, bcc), each address on its own"
        + (f", read from: {read}" if read else "")
        + ". Addresses in the body or subject don't count as recipients; an address in "
        "any other field makes the call unclear",
    )


#: "So prüft oc8 das" for a tightening recipients condition on a tool whose
#: recipients no capa declares: every call is doubt, and doubt holds.
_HOW_UNDECLARED: Final = (
    "Die Empfänger dieser Aktion sind nicht angegeben: jeder Aufruf gilt als unklar "
    "und wird angehalten",
    "This action's recipients are not declared: every call counts as unclear and is held",
)


def _how_record(cp: CheckPath, read_label: str) -> tuple[str, str]:
    label = cp.field.split(".")[-1]
    return (
        f"Feld '{label}' aus dem Datensatz, vor dem Aufruf gelesen mit '{read_label}'",
        f"Field '{label}' of the record, read with '{read_label}' before the call",
    )


def _listing_missing(scope: RuleScope, catalog: Sequence[ConnectionActions]) -> bool:
    """Whether a connection in scope has no tool listing in this process, so
    its arguments are not known here."""
    if scope.connection is not None:
        return any(c.connection == scope.connection and not c.schema_known for c in catalog)
    return any(not c.schema_known for c in catalog)


def _uncheckable(digest: str, reason: str, **more: Any) -> RuleStatus:
    return RuleStatus(digest, "uncheckable", {"reason": reason, **more})


def _one_tool(scope: RuleScope) -> bool:
    """A scope of exactly one action: one tool, or one own action (which
    names its tool)."""
    return (
        scope.connection is not None
        and scope.tool is not None
        and scope.kind is None
        and not scope.except_tools
    )


def _tool_scoped(scope: RuleScope) -> bool:
    """A scope of one tool of a connection, with or without its kind or an
    own action of it: what a recipients condition may be on."""
    return scope.connection is not None and scope.tool is not None and not scope.except_tools


def _recipients_check(
    digest: str,
    rule: GuardrailRule,
    cond: RuleCondition,
    conn: ConnectionActions,
    option: FieldOption | None,
) -> RuleStatus | tuple[str, str]:
    """A recipients condition's verdict on the rule's one tool: a final
    status, or its "So prüft" sentence (module docstring)."""
    scope = rule.scope
    declared = conn.recipient_fields
    paths = declared.get(scope.tool or "") if declared is not None else None
    if paths is None:
        actions = scope_actions(scope, conn)
        if not actions or all(a.right == "read" for a in actions):
            # An undeclared read is never one a recipients condition applies
            # to (R1c, `facts._recipients`): it holds nothing.
            return _uncheckable(
                digest,
                "field_not_offered",
                field=cond.field.model_dump(mode="json", exclude_none=True),
            )
        if condition_loosens(cond, rule):
            return _uncheckable(digest, "recipients_undeclared", tool=scope.tool)
        return _HOW_UNDECLARED
    if option is not None and option.type == cond.type:
        return _how(option, paths)
    return _uncheckable(
        digest, "field_not_offered", field=cond.field.model_dump(mode="json", exclude_none=True)
    )


def _parent(path: str) -> str:
    return path.rpartition(".")[0]


def _check_path_problem(
    digest: str, cp: CheckPath, conn: ConnectionActions, acting: ActionEntry
) -> RuleStatus | None:
    """Why `cp` cannot be checked for calls of `acting` (None when it can,
    or when the listing does not say yet: `_record_check` waits for it)."""
    read = next((a for a in conn.actions if a.tool == cp.read_tool), None)
    if read is None or read.tier != "read" or read.right != "read":
        return _uncheckable(digest, "read_tool_not_offered", read_tool=cp.read_tool)
    undeclared = seam_problem(conn, cp)
    if undeclared is not None:
        return _uncheckable(digest, undeclared[0], **undeclared[1])
    if _parent(cp.field) != _parent(cp.response_id):
        # The id proves which record was read; the field must be that record's.
        return _uncheckable(digest, "record_path_mismatch", field=cp.field)
    if not conn.schema_known or acting.input_schema is None:
        return None
    # A listed schema without readable `properties` declares no arguments.
    raw_props = acting.input_schema.get("properties")
    props: Mapping[str, Any] = raw_props if isinstance(raw_props, Mapping) else {}
    for path in [*cp.from_call.values(), *cp.call_guard]:
        if path.split(".")[0] not in props:
            return _uncheckable(digest, "field_not_offered", field={"source": "arg", "path": path})
    for name, fixed in cp.fixed.items():
        if name not in props:
            continue
        # The read is pinned to what the call names itself (an entity, a
        # model): only a call carrying that same value is this record's.
        guard = cp.call_guard.get(name, _NO_GUARD)
        if type(guard) is not type(fixed) or guard != fixed:
            return _uncheckable(digest, "check_path_unguarded", argument=name)
    return None


_NO_GUARD = object()


def _record_check(
    digest: str, rule: GuardrailRule, catalog: Sequence[ConnectionActions]
) -> tuple[RuleStatus | None, bool, list[tuple[str, str]]]:
    """The record conditions' verdict: (a final status or None, whether the
    tool listing is still unknown, the "So prüft" sentences)."""
    scope = rule.scope
    conn = next((c for c in catalog if c.connection == scope.connection), None)
    acting = (
        next((a for a in conn.actions if a.tool == scope.tool), None) if conn is not None else None
    )
    if conn is None or acting is None:
        return None, False, []  # `check_rule` names the unknown tool
    hows: list[tuple[str, str]] = []
    unknown = False
    for cond in _record_conditions(rule):
        cp = cond.field.check_path
        assert cp is not None  # a record field has one (model)
        problem = _check_path_problem(digest, cp, conn, acting)
        if problem is not None:
            return problem, False, []
        if not conn.schema_known or acting.input_schema is None:
            unknown = True
        read_label = next(a.label for a in conn.actions if a.tool == cp.read_tool)
        hows.append(_how_record(cp, read_label))
    return None, unknown, hows


def _check(
    rule: GuardrailRule,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction],
    *,
    tested: bool,
) -> RuleStatus:
    """`check_rule`; with `tested`, the rule's record conditions passed
    their real-example test, so they count as checked."""
    digest = rule_hash(rule)
    scope = rule.scope
    how_de: list[str] = []
    how_en: list[str] = []
    if _own_action_scoped(rule):
        if rule.limit is not None:
            # `evaluate.limits_for` never counts an own-action rule's limit.
            return _uncheckable(digest, "limit_scope_unsupported")
        action = next((a for a in own_actions if a.id == scope.own_action), None)
        if action is None or (action.connection, action.tool) != (scope.connection, scope.tool):
            return _uncheckable(digest, "unknown_own_action", own_action=scope.own_action)
        verdict, detail = own_action_check(action, catalog)
        if verdict != "checkable":
            return RuleStatus(digest, verdict, detail)
        how_de.append(detail["how"])
        how_en.append(detail["how_en"])
    records = bool(_record_conditions(rule))
    if records and not _one_tool(scope):
        return _uncheckable(digest, "record_scope_unsupported")
    if any(c.field.source == "recipients" for c in rule.conditions) and not _tool_scoped(scope):
        return _uncheckable(digest, "recipients_scope_unsupported")
    if is_text_only(rule):
        return RuleStatus(digest, "pending", {})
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
        if scope.tool is not None and scope.kind is not None and not scope_actions(scope, conn):
            return _uncheckable(digest, "kind_not_of_tool", tool=scope.tool)
    if rule.limit is not None and (scope.connection is None or scope.kind is not None):
        return _uncheckable(digest, "limit_scope_unsupported")
    undecided = False
    if rule.conditions:
        fields = {field_key(f.ref): f for f in scope_fields(scope, catalog)}
        for cond in rule.conditions:
            if cond.field.source == "record":
                continue  # `_record_check`
            option = fields.get(field_key(cond.field))
            if cond.field.source == "recipients" and conn is not None:
                said = _recipients_check(digest, rule, cond, conn, option)
                if isinstance(said, RuleStatus):
                    return said
                de, en = said
            elif option is None or option.type != cond.type:
                if cond.field.source == "arg" and _listing_missing(scope, catalog):
                    undecided = True
                    continue
                return _uncheckable(
                    digest,
                    "field_not_offered",
                    field=cond.field.model_dump(mode="json", exclude_none=True),
                )
            else:
                de, en = _how(option)
            if de not in how_de:
                how_de.append(de)
                how_en.append(en)
    if records:
        problem, unknown, hows = _record_check(digest, rule, catalog)
        if problem is not None:
            return problem
        undecided = undecided or unknown
        for de, en in hows:
            if de not in how_de:
                how_de.append(de)
                how_en.append(en)
    if undecided:
        return RuleStatus(digest, "pending", {"reason": "schema_unknown"})
    if records and not tested:
        return RuleStatus(digest, "pending", {"reason": "test_pending"})
    if rule.limit is not None:
        per = {"day": ("Tag", "day"), "hour": ("Stunde", "hour")}[rule.limit.per]
        how_de.append(f"Zählt die Aufrufe pro {per[0]}")
        how_en.append(f"Counts the calls per {per[1]}")
    if not how_de:
        how_de.append("Gilt für jeden Aufruf, ohne Bedingung")
        how_en.append("Applies to every call, unconditionally")
    return RuleStatus(digest, "checkable", {"how": "; ".join(how_de), "how_en": "; ".join(how_en)})


def check_rule(
    rule: GuardrailRule,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction] = (),
) -> RuleStatus:
    """The rule's check status against `catalog`; see the module docstring.
    `own_actions`: those of every version the rule may be read with."""
    return _check(rule, catalog, own_actions, tested=False)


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


def _first_status(
    rule: GuardrailRule,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction] = (),
) -> RuleStatus:
    """A new row's verdict at save: the check for an unconditional rule (it
    reads no field) or an own-action one, `pending` for the background
    otherwise (a record rule's real-example test included)."""
    if _own_action_scoped(rule) or not (
        rule.conditions or rule.limit is not None or is_text_only(rule)
    ):
        return check_rule(rule, catalog, own_actions)
    return RuleStatus(rule_hash(rule), "pending", {})


def own_actions_of(*sets: GuardrailSet | None) -> list[OwnAction]:
    """The own actions of every set given, each id once (an id names one
    signature, so the same id is the same own action)."""
    out: dict[str, OwnAction] = {}
    for gs in sets:
        for action in gs.own_actions if gs is not None else ():
            out.setdefault(action.id, action)
    return list(out.values())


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
    member_id: uuid.UUID | None,
) -> None:
    """A status row for each rule version of `gs` that has none yet (module
    docstring). A row that exists keeps its verdict: the hash pins what was
    checked. Own actions are those of `gs` and of the published version. A
    record rule's test reads for `member_id`, who saves it."""
    known = await stored_statuses(db, agent_id=agent.id)
    published = await _published(db, agent)
    own = own_actions_of(gs, published[2] if published else None)
    new: dict[tuple[str, str], tuple[GuardrailRule, RuleStatus]] = {}
    for rule in gs.rules:
        key = (rule.id, rule_hash(rule))
        if key not in known and key not in new:
            status = _first_status(rule, catalog, own)
            if member_id is not None and status.check == "pending" and _record_conditions(rule):
                detail = {**status.detail, ASKED_BY: str(member_id)}
                status = replace(status, detail=detail)
            new[key] = (rule, status)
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
    from oc8.guardrails.instant import parse_instant, waits_for_listing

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
        own = own_actions_of(working, published[2] if published else None)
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
        draft = parse_instant(
            text, catalog=catalog, scope_hint=hint, internal_domains=domains, own_actions=own
        )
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
                        own_actions=own,
                    )
            except InterpreterUnavailable:
                out[key] = None
                continue
            except GuardrailNotUnderstood:
                out[key] = "not_understood"
                continue
        if waits_for_listing(check_rule(draft.rule, catalog, own)):
            # Read onto an own action whose tool listing this process does
            # not hold: no answer yet, so a later refresh reads it again --
            # never "not understood" for good.
            out[key] = None
            continue
        # Accepting the proposal replaces the text-only rule in place.
        out[key] = replace(draft, rule=draft.rule.model_copy(update={"id": rule.id}))
    return out


# -- the real-example test -----------------------------------------------------------


@dataclass(frozen=True)
class RecordTest:
    """The outcome of a record rule's real-example test: `ok`, or why not
    (`reason`), and per record condition what the test read (`evidence`:
    `index` -- the condition's index in the rule --, `read_tool`,
    `example_id`, `value`, `tested_at`). Anything else in an evidence item
    is dropped, a label of the example included (owner decision D1: the
    example is shown by its id only)."""

    ok: bool
    reason: str
    evidence: list[dict[str, Any]]


#: The most record rules one refresh tests; the rest wait for the next
#: refresh (pending, strict).
MAX_TESTED: Final = 5

#: The member a waiting test reads for, on its row's `detail`: who saved the
#: rule, or asked for the retest. Never shown (`api.v1.agent_guardrails`).
ASKED_BY: Final = "asked_by"

#: Structural failures: the rule cannot be checked as it is (final). Any
#: other failure (a timeout, an unreachable system) leaves it pending.
TEST_FAILURES: frozenset[str] = frozenset(
    {
        "no_example",
        "entity_from_call",
        "missing",
        "type",
        "ambiguous",
        "id_mismatch",
        "refused",
        "personal_login",
        NO_DATA_ACCESS,
        "incomplete",
    }
)

#: What a test result may store and show: the example's id (at most this
#: long), the compared value, and nothing else of the record (D1).
_EVIDENCE_KEYS = ("index", "read_tool", "example_id", "entity", "value", "tested_at")
_EVIDENCE_TEXT_MAX = 64

Tester = Callable[..., Coroutine[Any, Any, "RecordTest | None"]]


#: The real-example test (`record_source.probe_check_path`), called as
#: `_tester(db, agent, rule, member_id=..., example_id=..., entity=...)` on a
#: session of its own; None means "try again later". Swapped out in tests.
_tester: Tester = probe_check_path

Tests = Mapping[tuple[str, str], "RecordTest | None"]


def _wants_test(
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus | None,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction],
) -> bool:
    if row is not None and (
        row.check == "checkable" or (row.detail or {}).get("reason") in _FINAL_REASONS
    ):
        return False
    return check_rule(rule, catalog, own_actions).detail.get("reason") == "test_pending"


async def pending_probe(
    tenant_id: uuid.UUID, agent_id: uuid.UUID
) -> dict[tuple[str, str], RecordTest | None]:
    """Real-example tests for the agent's record rules that wait for one,
    by (rule id, hash): a `RecordTest`, or None (no answer; try again
    later). Each reads for the person who asked for it (`ASKED_BY`), and one
    nobody asked for is refused. Reads in a session it closes before any test; each test runs on
    its own short session, never inside the refresh's write transaction. At
    most `MAX_TESTED` tests."""
    from oc8.db.session import tenant_session

    async with tenant_session(tenant_id) as db:
        agent = await db.get(m.Agent, agent_id)
        if agent is None or agent.tenant_id != tenant_id or agent.deleted_at is not None:
            return {}
        working = parse_guardrails(agent.guardrails or None, strict=False)
        published = await _published(db, agent)
        rules = _all_rules(working, published[2] if published else None)
        if not any(_record_conditions(r) for r in rules.values()):
            return {}
        own = own_actions_of(working, published[2] if published else None)
        known = await stored_statuses(db, agent_id=agent.id)
        catalog = await agent_catalog(db, agent)
        wanted: list[tuple[tuple[str, str], GuardrailRule, dict[str, Any]]] = []
        for key, rule in rules.items():
            row = known.get(key)
            if _wants_test(rule, row, catalog, own):
                chosen = (row.detail or {}) if row else {}
                wanted.append((key, rule, chosen))
            if len(wanted) >= MAX_TESTED:
                break
    out: dict[tuple[str, str], RecordTest | None] = {}
    for key, rule, chosen in wanted:
        try:
            async with tenant_session(tenant_id) as db:
                agent = await db.get(m.Agent, agent_id)
                if agent is None:
                    return out
                out[key] = await _tester(
                    db,
                    agent,
                    rule,
                    member_id=_asked_by(chosen),
                    example_id=chosen.get("example_id"),
                    entity=chosen.get("entity"),
                )
        except Exception as exc:
            logger.warning(
                "guardrails: the real-example test of rule %s failed: %s",
                rule.id,
                type(exc).__name__,
            )
            out[key] = None
    return out


def _asked_by(detail: Mapping[str, Any]) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(detail.get(ASKED_BY)))
    except ValueError:
        return None


def _capped(value: Any) -> Any:
    if isinstance(value, str):
        return value[:_EVIDENCE_TEXT_MAX]
    return value


def _scalar(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return value is None or isinstance(value, str | int | bool)


def _evidence(test: RecordTest) -> list[dict[str, Any]]:
    """What of a test is kept: the evidence keys, the id capped, a value
    only when it is a plain scalar."""
    out: list[dict[str, Any]] = []
    for raw in test.evidence:
        item = {k: _capped(raw.get(k)) for k in _EVIDENCE_KEYS}
        if not _scalar(raw.get("value")):
            item["value"] = None
        out.append(item)
    return out


def _compared_field(rule: GuardrailRule, index: int) -> str | None:
    cp = rule.conditions[index].field.check_path
    return cp.field if cp is not None else None


async def _audit_test(
    db: AsyncSession,
    agent: m.Agent,
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus,
    test: RecordTest,
    evidence: list[dict[str, Any]],
    *,
    asked_by: uuid.UUID | None,
) -> None:
    """One audit event per test: who asked for it, whether it passed, and per
    condition the field, the read tool and the entity it was read as. Neither
    the compared value nor the example's id: people without a right to the
    record read the audit."""
    await append_event(
        db,
        tenant_id=agent.tenant_id,
        actor_type="system",
        actor_id=None,
        category="authz",
        action=TESTED,
        resource={
            "agent_id": str(agent.id),
            "rule_id": rule.id,
            "rule_hash": row.rule_hash,
            "asked_by": str(asked_by) if asked_by is not None else None,
            "ok": test.ok,
            "failure": None if test.ok else test.reason,
            "conditions": [
                {
                    "index": item["index"],
                    "field": _compared_field(rule, item["index"]),
                    "read_tool": item["read_tool"],
                    "entity": item["entity"],
                }
                for item in evidence
            ],
        },
    )


def _kept_tested(row: m.AgentGuardrailRuleStatus | None) -> dict[str, Any]:
    """The row's tested entities as a detail fragment (kept across a retest
    and a failed test of the same version), or nothing."""
    tested = (row.detail or {}).get(TESTED_ENTITIES) if row is not None else None
    if isinstance(tested, list) and tested:
        return {TESTED_ENTITIES: list(tested)}
    return {}


def _tested_entities(
    rule: GuardrailRule, evidence: Sequence[Mapping[str, Any]], prior: Mapping[str, Any]
) -> list[str]:
    """The entities the rule's check paths that take their entity from the
    call were tested on: those of earlier passes of this version plus this
    pass's (each evidence item of such a condition names its entity). A
    run reads such a check path only on a call naming one of them
    (`lookup.planned`). None for a rule whose check paths fix their
    entity."""
    from_call = {
        i
        for i, c in enumerate(rule.conditions)
        if c.field.check_path is not None and entity_from_call(c.field.check_path)
    }
    if not from_call:
        return []
    found = {e for e in prior.get(TESTED_ENTITIES, []) if usable_entity(e)}
    for item in evidence:
        if item.get("index") in from_call and usable_entity(item.get("entity")):
            found.add(item["entity"])
    return sorted(found)


def _covers(rule: GuardrailRule, test: RecordTest) -> bool:
    """Whether `test`'s evidence names each record condition of `rule`
    exactly once, and nothing else."""
    wanted = [i for i, c in enumerate(rule.conditions) if c.field.source == "record"]
    got: list[int] = []
    for item in test.evidence:
        index = item.get("index")
        if not isinstance(index, int) or isinstance(index, bool):
            return False
        got.append(index)
    return sorted(got) == wanted


async def _apply_test(
    db: AsyncSession,
    agent: m.Agent,
    rule: GuardrailRule,
    row: m.AgentGuardrailRuleStatus,
    test: RecordTest,
    *,
    catalog: Sequence[ConnectionActions],
    own_actions: Sequence[OwnAction],
) -> bool:
    """Write a test's outcome to `row`; False when it decides nothing (a
    transient failure: the row stays pending)."""
    if test.ok and not _covers(rule, test):
        # A pass must speak for exactly the rule's record conditions.
        test = RecordTest(ok=False, reason="incomplete", evidence=[])
    prior = _kept_tested(row)
    asked_by = _asked_by(row.detail or {})
    if test.ok:
        status = _check(rule, catalog, own_actions, tested=True)
        if status.check != "checkable":
            return False
        evidence = _evidence(test)
        row.check = "checkable"
        row.detail = dict(status.detail)
        tested = _tested_entities(rule, evidence, prior)
        if tested:
            row.detail[TESTED_ENTITIES] = tested
        row.check_path = {"conditions": evidence}
    elif test.reason in TEST_FAILURES:
        evidence = []
        row.check = "uncheckable"
        row.detail = {"reason": "test_failed", "failure": test.reason, **prior}
        row.check_path = None
    else:
        return False
    await _audit_test(db, agent, rule, row, test, evidence, asked_by=asked_by)
    return True


async def refresh_statuses(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    proposals: Proposals | None = None,
    tests: Tests | None = None,
) -> list[str]:
    """Interpret, check, test and put into effect; see the module
    docstring. Returns the ids of the rules that took effect. Without
    `proposals` the text-only rules are interpreted first
    (`interpret_pending`), without `tests` the record rules are tested first
    (`pending_probe`), each on sessions of its own; `db` is used only to
    write."""
    from oc8.guardrails.instant import RuleDraft

    if proposals is None:
        proposals = await interpret_pending(tenant_id, agent_id)
    if tests is None:
        tests = await pending_probe(tenant_id, agent_id)
    agent = await db.get(m.Agent, agent_id)
    if agent is None or agent.tenant_id != tenant_id or agent.deleted_at is not None:
        return []
    working = parse_guardrails(agent.guardrails or None, strict=False)
    published = await _published(db, agent)
    rules = _all_rules(working, published[2] if published else None)
    if not rules:
        return []
    own = own_actions_of(working, published[2] if published else None)
    catalog = await agent_catalog(db, agent)

    had = await stored_statuses(db, agent_id=agent.id)
    await _insert(
        db,
        agent,
        [(r, _first_status(r, catalog, own)) for k, r in rules.items() if k not in had],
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
        status = check_rule(rule, catalog, own)
        detail = dict(status.detail)
        if detail.get("reason") == "test_pending":
            test = tests.get(key)
            if test is not None and await _apply_test(
                db, agent, rule, row, test, catalog=catalog, own_actions=own
            ):
                continue
            # The person's example and entity, and the entities tested so
            # far, stay for the next test (`retest`).
            for chosen in ("example_id", "entity", TESTED_ENTITIES):
                value = (row.detail or {}).get(chosen)
                if value is not None:
                    detail[chosen] = value
        asked_by = (row.detail or {}).get(ASKED_BY)
        if status.check == "pending" and asked_by is not None:
            # Whatever it waits for now, its test is still this person's.
            detail[ASKED_BY] = asked_by
        if status.check != row.check or detail != dict(row.detail or {}):
            row.check = status.check
            row.detail = detail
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


def _valid_example_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and 0 < len(value) <= _EVIDENCE_TEXT_MAX


class InvalidExampleId(ValueError):
    """An example id `retest` cannot use: neither an int nor a text of 1 to
    64 characters."""


class InvalidEntity(ValueError):
    """An entity `retest` cannot use: not a technical name
    (`model.ENTITY_PATTERN`)."""


async def retest(
    db: AsyncSession,
    agent: m.Agent,
    rule_id: str,
    *,
    member_id: uuid.UUID | None,
    example_id: Any = None,
    entity: Any = None,
) -> None:
    """Test the working copy's rule `rule_id` again, for the signed-in
    person `member_id`: its row goes back to
    `pending` (`test_pending`, out of effect until it passes again), with
    the person's `example_id` and `entity` for the test when given (on the
    row, never in the rule, so not in its hash). The entity only picks the
    example of a check path whose entity comes from each call; a run still
    reads the call's own. A refresh is scheduled for after the commit.
    Raises `LookupError` for a rule the working copy lacks,
    `InvalidExampleId` (a `ValueError`) for an `example_id` that is neither
    an int nor a text of 1 to 64 characters, `InvalidEntity` (a
    `ValueError`) for an `entity` that is not a technical name, and
    `ValueError` for a rule with no record condition."""
    if example_id is not None and not _valid_example_id(example_id):
        raise InvalidExampleId("example_id must be an integer or a text of 1 to 64 characters")
    if entity is not None and not usable_entity(entity):
        raise InvalidEntity("entity must be a technical name such as account.move")
    working = parse_guardrails(agent.guardrails or None, strict=False)
    rule = next((r for r in working.rules if r.id == rule_id), None)
    if rule is None:
        raise LookupError(rule_id)
    if not _record_conditions(rule):
        raise ValueError(f"rule {rule_id} reads no record")
    digest = rule_hash(rule)
    row = (await stored_statuses(db, agent_id=agent.id)).get((rule.id, digest))
    detail: dict[str, Any] = {"reason": "test_pending"}
    if member_id is not None:
        detail[ASKED_BY] = str(member_id)
    if example_id is not None:
        detail["example_id"] = example_id
    if entity is not None and any(
        c.field.check_path is not None and entity_from_call(c.field.check_path)
        for c in rule.conditions
    ):
        # Only a check path that takes its entity from the call uses one.
        detail["entity"] = entity
    detail.update(_kept_tested(row))
    if row is None:
        await _insert(db, agent, [(rule, RuleStatus(digest, "pending", detail))])
    else:
        row.check = "pending"
        row.detail = detail
        row.check_path = None
        row.effective_since = None
    await db.flush()
    schedule_refresh(agent.tenant_id, agent.id, db=db)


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

        # The model calls and the real-example tests first, on sessions of
        # their own; then one short transaction writes.
        proposals = await interpret_pending(tenant_id, agent_id)
        tests = await pending_probe(tenant_id, agent_id)
        async with tenant_session(tenant_id) as session:
            await refresh_statuses(
                session,
                tenant_id=tenant_id,
                agent_id=agent_id,
                proposals=proposals,
                tests=tests,
            )

    if db is None:
        _spawn(_job)
        return

    from oc8.realtime.emit import publish_after_commit

    async def _after_commit() -> None:
        _spawn(_job)

    publish_after_commit(db, _after_commit)
