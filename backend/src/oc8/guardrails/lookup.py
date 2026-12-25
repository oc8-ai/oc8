"""The record lookup before a call: read the record a call acts on through a
rule's stored check path (`model.CheckPath`) and compare one field of it.

No model is involved: what to read is fixed at setup (the check path is part
of the rule and its hash), the read arguments come from the call by fixed
paths, and the value is one field at a fixed path of the response.

`planned`, `read_request` and `read_value` are pure. `resolve_record_facts`
runs the reads through an injected `ReadCaller` (the runtime wires the
agent's own MCP session), so every runtime shares one executor; its result
feeds `facts.call_facts(record_values=...)`.

Safety properties:

- **Read-only, proven** (`lookup_permitted`). A lookup calls only a tool of
  the call's own connection, with the agent's own credentials, that the
  Stage 1 tiers call a read: `classify_tier(..., core=False) == "read"`,
  `pdp.required_right == "read"`, annotations that do not say
  `readOnlyHint: false` or `destructiveHint: true`, and not listed by the
  connection's config as outward, destructive or irreversible at all (an
  outward skip spec does not qualify it). And the agent must be able to run
  that read on its own: `runtime.offers`, `static_state` `auto`, and the
  real gate's verdict on this very read an ALLOW -- `decide_connection_call`
  with the read's arguments matched against the set's own actions (which
  `static_state` ignores) and the attributes and value the connection's
  specs extract from them (so an admin frame's condition on the read
  holds), as `b_authorize` decides a call. Anything else is refused, and a
  write or outward tool is never called.
- **Strict limits.** `LOOKUP_TIMEOUT_S` per read, `LOOKUP_BUDGET_S` per
  call as a hard wall, at most `MAX_LOOKUPS_PER_CALL` reads sent per call.
  Reads run one after the other; each read, and the usage count before it,
  runs as a task the executor waits for no longer than its deadline. On the
  deadline the task is cancelled and not awaited, so a read that swallows
  its cancellation cannot hold the call; an answer after the deadline is a
  `timeout`. Several check paths sharing one read request (same tool, same
  arguments) share one read. Reads past the cap or the budget are
  `skipped`.
- **In effect only.** Only rules in effect (accepted and checked for this
  version) read anything. A rule not in effect only ever tightens (its
  record fields stay doubt), so reading for it could only loosen it.
- **Tested entities only.** A check path that takes its entity from the
  call (a `from_call` argument beside the record id: the seam's entity
  argument) was tested on the entities the person named
  (`TESTED_ENTITIES` on the rule's status). On a call naming any other
  entity -- or none -- it reads nothing and its field is doubt: a field of
  the same name can mean something else on another kind of record. When
  rules share one check path, every one of them must have tested the
  call's entity.
- **Doubt.** Every failure is doubt (`FieldValue(True, False, None)`):
  refused, usage limit full, timeout, error, a response that is not JSON
  (prose around JSON included), a record id that is absent or differs from
  the requested one, a list where one record or one value was expected
  (`ambiguous`), a missing field (`None`, or `False`, an Odoo-style empty
  field, unless a boolean condition reads it), a non-finite number. The evaluator's M3 rule
  applies unchanged: doubt never loosens, a tightening condition in doubt
  matches. A `call_guard` that the call carries with another value of the
  same type means the rule's record is not this call's
  (`not_applicable`, `FieldValue(False, False, None)`: no hold, no
  loosening); a guard or read argument the call lacks, or carries as a
  non-scalar or another type, is doubt, and so is a missing record id.
- **Usage.** Each read takes a count from every usage limit covering its
  read tool (`runtime.usage_limits`, `b_usage_limit.reserve_usage`, tool key
  = the connection), as any other read does; a full limit is doubt. The
  count is kept once the read was sent.
- **No caching.** Values are read for this call and never kept across calls.
- **No new data channel.** Nothing a lookup reads is handed to the model:
  only the compared field's value leaves this module, as a `FieldValue`.
  `audit_lookups` stores the read tool, the record id, the rule ids, the
  status, the duration and -- only when the read succeeded -- the compared
  value; never the response, other arguments or credentials. A failed read
  logs only the exception's type, the read tool and the connection.
- **TOCTOU residual risk (owner decision).** Exactly one read per call,
  immediately before `authorize`, with the record id checked against the
  response. There is no second read before the call is dispatched, so the
  far system may change the field in between (bounded by the gate time plus
  `LOOKUP_BUDGET_S`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.agent.bulk_calls import stands_for
from oc8.agent.harness.stages.b_risk_tier import RiskTier, classify_tier
from oc8.agent.harness.stages.b_usage_limit import UsageHold, reserve_usage
from oc8.agent.mcp_auth import declared_recipient_fields
from oc8.agent.tool_semantics import extract_attributes, extract_value
from oc8.authz import pdp
from oc8.authz.pdp import Decision, Effect
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.evaluate import (
    in_effect,
    kinds_of,
    known_own,
    rule_applies,
    static_state,
)
from oc8.guardrails.facts import call_facts, dig, field_key, nth_record_key
from oc8.guardrails.model import CheckPath, FieldRef, RuleStatus
from oc8.guardrails.own_actions import matching
from oc8.guardrails.runtime import (
    GuardrailContext,
    decide_connection_call,
    offers,
    usage_limits,
)
from oc8.guardrails.subjects import bulk_records

logger = logging.getLogger(__name__)

LOOKUP_TIMEOUT_S: Final = 4.0
LOOKUP_BUDGET_S: Final = 8.0
MAX_LOOKUPS_PER_CALL: Final = 3
LOOKUP_EVENT: Final = "agent.guardrail.lookup"

LookupStatus = Literal[
    "ok",
    "not_applicable",
    "guard",
    "no_id",
    "refused",
    "limit",
    "skipped",
    "timeout",
    "error",
    "unparseable",
    "ambiguous",
    "id_mismatch",
    "missing",
]

#: (read tool name, arguments) -> the tool's text output.
ReadCaller = Callable[[str, dict[str, Any]], Awaitable[str]]
#: A tool name -> its MCP annotations, or None when unknown.
AnnotationsOf = Callable[[str], Mapping[str, Any] | None]

_DOUBT = FieldValue(applicable=True, present=False, value=None)
_NOT_APPLICABLE = FieldValue(applicable=False, present=False, value=None)
#: Config lists that make a tool anything but a read, whatever its arguments.
_NOT_READ_LISTS = ("outward_tools", "destructive_tools", "irreversible_tools")
#: Nothing at a path (`_at`).
_ABSENT = object()
#: Tasks cancelled at their deadline and not awaited: kept referenced until
#: they end, so they are not collected while still running.
_ABANDONED: set[asyncio.Future[Any]] = set()


@dataclass(frozen=True)
class ReadRequest:
    read_tool: str
    arguments: dict[str, Any]
    record_id: str | int


@dataclass(frozen=True)
class LookupResult:
    key: tuple[str, str]
    value: FieldValue
    status: LookupStatus
    read_tool: str
    record_id: str | int | None
    duration_ms: int
    rule_ids: tuple[str, ...]


def _is_scalar(value: Any) -> bool:
    return isinstance(value, str | int | float | bool)


def _at(arguments: Mapping[str, Any], path: str) -> Any:
    """The value at a dotted path through objects only; `_ABSENT` when it is
    missing or the path runs into anything else (a list included)."""
    node: Any = arguments
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return _ABSENT
        node = node[part]
    return node


def _record_ref(cp: CheckPath) -> FieldRef:
    return FieldRef(source="record", check_path=cp)


#: The status detail key of the entities a rule's check paths that take
#: their entity from the call were tested on (`status`, editors only).
TESTED_ENTITIES: Final = "tested_entities"


def entity_from_call(cp: CheckPath) -> bool:
    """Whether `cp` takes more than the record id from the call: only the
    seam's entity argument may be (`record_source.seam_problem`)."""
    return any(arg != cp.id_arg for arg in cp.from_call)


def _entity_tested(cp: CheckPath, status: RuleStatus | None, arguments: Mapping[str, Any]) -> bool:
    """Whether the call's entity is one `cp` was tested on for the rule
    whose `status` it is; always for a check path that fixes its entity."""
    if not entity_from_call(cp):
        return True
    tested = status.detail.get(TESTED_ENTITIES) if status is not None else None
    if not isinstance(tested, list):
        return False
    for arg, call_path in cp.from_call.items():
        if arg == cp.id_arg:
            continue
        got = _at(arguments, call_path)
        if not isinstance(got, str) or got not in tested:
            return False
    return True


def planned(
    ctx: GuardrailContext,
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    arguments: Mapping[str, Any],
    called_as: str | None = None,
) -> list[tuple[CheckPath, tuple[str, ...], bool]]:
    """The check paths of every applicable rule's record conditions, in rule
    order, deduplicated: each with the ids of the rules that read it and
    whether any condition reading it is a `boolean` one. Own actions are
    matched as `call_facts` matches them. A rule not in effect reads
    nothing (its record fields stay doubt: it only ever tightens), nor does
    one whose own action dangles (a doubt floor whose conditions are never
    judged). A check path whose entity comes from the call is left out when
    a rule reading it was not tested on the call's entity (`_entity_tested`):
    its field stays doubt, unread. `called_as`: the bulk tool this call is
    one record of (`planned_reads`); a rule on either tool applies."""
    gs = ctx.rules
    kinds = kinds_of(tier, right)
    names = [tool] if called_as is None else [tool, called_as]
    own = {
        name: matching(gs.own_actions, connection=connection, tool=name, arguments=arguments)
        for name in names
    }
    order: list[tuple[str, str]] = []
    paths: dict[tuple[str, str], CheckPath] = {}
    rules: dict[tuple[str, str], list[str]] = {}
    boolean: dict[tuple[str, str], bool] = {}
    untested: set[tuple[str, str]] = set()
    for rule in gs.rules:
        status = ctx.statuses.get(rule.id)
        if not in_effect(rule, status):
            continue
        known = known_own(gs, rule) if rule.scope.own_action is not None else frozenset()
        if rule.scope.own_action is not None and not known:
            continue
        if not any(
            rule_applies(
                rule,
                connection=connection,
                tool=name,
                kinds=kinds,
                own_actions=own[name],
                known_own=known,
            )
            for name in names
        ):
            continue
        for cond in rule.conditions:
            cp = cond.field.check_path
            if cond.field.source != "record" or cp is None:
                continue
            key = field_key(cond.field)
            if key not in paths:
                order.append(key)
                paths[key] = cp
                rules[key] = []
                boolean[key] = False
            if rule.id not in rules[key]:
                rules[key].append(rule.id)
            boolean[key] = boolean[key] or cond.type == "boolean"
            if not _entity_tested(cp, status, arguments):
                untested.add(key)
    return [(paths[k], tuple(rules[k]), boolean[k]) for k in order if k not in untested]


@dataclass(frozen=True)
class PlannedRead:
    """One check path of one record the call acts on."""

    path: CheckPath
    rule_ids: tuple[str, ...]
    boolean: bool
    #: What the read's arguments come from.
    arguments: Mapping[str, Any]
    #: Which record of a bulk call; None for a call on one record.
    index: int | None = None

    @property
    def key(self) -> tuple[str, str]:
        return nth_record_key(field_key(_record_ref(self.path)), self.index)


def planned_reads(
    ctx: GuardrailContext,
    *,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    arguments: Mapping[str, Any],
    config: Mapping[str, Any] | None,
) -> list[PlannedRead]:
    """`planned` for every record the call acts on: a bulk call
    (`agent.bulk_calls`) is read record by record, for the rules on the bulk
    tool and on the single tool it stands for."""
    records = bulk_records(config, tool, arguments)
    single = stands_for(config, tool)
    calls: list[tuple[int | None, Mapping[str, Any]]] = (
        [(None, arguments)] if records is None else list(enumerate(records))
    )
    return [
        PlannedRead(cp, rule_ids, boolean, call, index)
        for index, call in calls
        for cp, rule_ids, boolean in planned(
            ctx,
            connection=connection,
            tool=single or tool,
            tier=tier,
            right=right,
            arguments=call,
            called_as=tool if single is not None else None,
        )
    ]


def read_request(cp: CheckPath, arguments: Mapping[str, Any]) -> ReadRequest | LookupStatus:
    """The read a check path makes for a call with `arguments`, or why
    there is none: `not_applicable` when the call carries a `call_guard`
    path with another value of the same type (the rule's record is not this
    call's); `guard` when a guard path is missing, not a scalar or of
    another type, or a read argument taken from the call is missing or not a
    scalar; `no_id` when the record id is missing, not an int or an empty
    text. The read's arguments are `fixed` plus the `from_call` values."""
    for guard_path, want in cp.call_guard.items():
        got = _at(arguments, guard_path)
        if got is _ABSENT or not _is_scalar(got) or type(got) is not type(want):
            return "guard"
        if got != want:
            return "not_applicable"
    record_id = _at(arguments, cp.from_call[cp.id_arg])
    if isinstance(record_id, bool) or not (
        isinstance(record_id, int) or (isinstance(record_id, str) and record_id.strip())
    ):
        return "no_id"
    read_args: dict[str, Any] = dict(cp.fixed)
    for read_arg, call_path in cp.from_call.items():
        value = _at(arguments, call_path)
        if value is _ABSENT or not _is_scalar(value):
            return "guard"
        read_args[read_arg] = value
    return ReadRequest(read_tool=cp.read_tool, arguments=read_args, record_id=record_id)


def read_requests(plan: Sequence[PlannedRead]) -> list[tuple[str, dict[str, Any]]]:
    """The reads a plan makes, for every record of the call: the tool and its
    arguments."""
    requests = [read_request(item.path, item.arguments) for item in plan]
    return [(r.read_tool, r.arguments) for r in requests if isinstance(r, ReadRequest)]


def read_value(
    cp: CheckPath, output: str, record_id: str | int, *, boolean: bool = False
) -> tuple[FieldValue, LookupStatus]:
    """The compared field from a read's text output, or doubt with why:
    `unparseable` (not JSON as a whole, or a non-finite number), `ambiguous` (a list or object where
    one id or one value was expected), `id_mismatch` (the response's id is
    absent or not the requested one, compared as text), `missing` (no value,
    or `False` -- an empty Odoo-style field -- unless `boolean`: a boolean
    condition reads this check path, so `False` is a value)."""
    try:
        data = json.loads(output)
    except (ValueError, TypeError):
        return _DOUBT, "unparseable"
    got_id = dig(data, cp.response_id.split("."))
    if isinstance(got_id, list | tuple | Mapping):
        return _DOUBT, "ambiguous"
    if got_id is None or isinstance(got_id, bool) or str(got_id) != str(record_id):
        return _DOUBT, "id_mismatch"
    value = dig(data, cp.field.split("."))
    if isinstance(value, list | tuple | Mapping):
        return _DOUBT, "ambiguous"
    if value is None or (value is False and not boolean):
        return _DOUBT, "missing"
    if isinstance(value, float) and not math.isfinite(value):
        return _DOUBT, "unparseable"
    return FieldValue(applicable=True, present=True, value=value), "ok"


def lookup_permitted(
    ctx: GuardrailContext,
    *,
    connection: str,
    read_tool: str,
    scopes: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    annotations: Mapping[str, Any] | None,
    arguments: Mapping[str, Any],
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
) -> bool:
    """Whether a lookup may call `read_tool` on `connection` with
    `arguments`; see the module docstring. `value_spec` and
    `attribute_specs`: the connection's, as the gate reads a call with
    them."""
    cfg = dict(config or {})
    if any(read_tool in (cfg.get(name) or []) for name in _NOT_READ_LISTS):
        return False
    if annotations is not None and (
        annotations.get("readOnlyHint") is False or annotations.get("destructiveHint")
    ):
        return False
    if pdp.required_right(read_tool, scopes) != "read":
        return False
    tier = classify_tier(
        read_tool,
        scopes=dict(scopes) if scopes is not None else None,
        config=cfg,
        annotations=dict(annotations) if annotations is not None else None,
        arguments=dict(arguments),
        core=False,
    )
    if tier != "read":
        return False
    if not offers(ctx, connection=connection, tool=read_tool, tier="read", right="read"):
        return False
    gs = ctx.rules
    statuses = ctx.statuses
    static = static_state(
        gs,
        statuses,
        connection=connection,
        tool=read_tool,
        tier="read",
        right="read",
        name_shared=connection in ctx.shared_names,
    )
    if static.state != "auto":
        return False
    decision = read_decision(
        ctx,
        connection=connection,
        read_tool=read_tool,
        config=cfg,
        arguments=arguments,
        input_schema=None,
        value_spec=value_spec,
        attribute_specs=attribute_specs,
    )
    return decision.effect is Effect.ALLOW


def read_decision(
    ctx: GuardrailContext,
    *,
    connection: str,
    read_tool: str,
    config: Mapping[str, Any],
    arguments: Mapping[str, Any],
    input_schema: Mapping[str, Any] | None,
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
) -> Decision:
    """The gate's verdict on this very read, made by the core and not by the
    model. `input_schema`: None where nobody knows what else the tool takes."""
    args = dict(arguments)
    specs = [dict(spec) for spec in attribute_specs]
    applicable = [spec for spec in specs if not spec.get("tools") or read_tool in spec["tools"]]
    facts = call_facts(
        connection=connection,
        tool=read_tool,
        tier="read",
        right="read",
        arguments=args,
        input_schema=input_schema,
        value_spec=value_spec,
        attribute_specs=specs,
        # A record condition on the read tool itself is doubt here (no
        # lookup for a lookup), so a tightening one refuses it.
        refs=[cond.field for rule in ctx.rules.rules for cond in rule.conditions],
        own_actions=ctx.rules.own_actions,
        # The capa's declared recipient paths, as the gate reads the call.
        recipient_fields=(declared_recipient_fields(dict(config)) or {}).get(read_tool),
    )
    return decide_connection_call(
        ctx,
        facts=facts,
        # A skill threshold is a floor on a call's value; a read moves no
        # value, and the gate holds the call itself under the run's skills
        # anyway, so a lookup that passes here loosens nothing they hold.
        skill_thresholds=(),
        value_eur=extract_value(args, dict(value_spec) if value_spec is not None else None),
        attributes=extract_attributes(args, applicable),
    )


@dataclass
class _Read:
    """One distinct read and the check paths it answers."""

    request: ReadRequest
    paths: list[PlannedRead]


def _result(
    plan: PlannedRead,
    value: FieldValue,
    status: LookupStatus,
    *,
    record_id: str | int | None = None,
    duration_ms: int = 0,
) -> LookupResult:
    return LookupResult(
        key=plan.key,
        value=value,
        status=status,
        read_tool=plan.path.read_tool,
        record_id=record_id,
        duration_ms=duration_ms,
        rule_ids=plan.rule_ids,
    )


class DeadlinePassed(Exception):
    """A step did not finish before its deadline."""


def _abandon(task: asyncio.Future[Any]) -> None:
    """Cancel `task` without waiting for it; keep it referenced until it
    ends and retrieve its outcome then, so nothing is logged as lost."""
    task.cancel()
    _ABANDONED.add(task)

    def done(t: asyncio.Future[Any]) -> None:
        _ABANDONED.discard(t)
        if not t.cancelled():
            t.exception()

    task.add_done_callback(done)


async def within_deadline[T](aw: Awaitable[T], deadline: float) -> T:
    """`aw`'s result if it has one by `deadline` (`time.monotonic`); else
    cancel it without awaiting and raise `DeadlinePassed`. An outcome that
    arrives after the deadline is late too. Also bounds a setup read
    (`setup_read`)."""
    task = asyncio.ensure_future(aw)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(deadline - time.monotonic(), 0))
    except BaseException:
        _abandon(task)
        raise
    if not done or time.monotonic() > deadline:
        _abandon(task)
        raise DeadlinePassed
    return task.result()


async def _one_read(
    ctx: GuardrailContext,
    read: _Read,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    connection: str,
    scopes: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    annotations_of: AnnotationsOf,
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
    call_read: ReadCaller,
    deadline: float,
) -> tuple[LookupStatus, str | None, int]:
    """Make one read by `deadline` (the call's budget): (status, output on
    `ok`, duration in ms). Never raises."""
    req = read.request
    started = time.monotonic()
    hold: UsageHold | None = None

    def ms() -> int:
        return int((time.monotonic() - started) * 1000)

    try:
        permitted = lookup_permitted(
            ctx,
            connection=connection,
            read_tool=req.read_tool,
            scopes=scopes,
            config=config,
            annotations=annotations_of(req.read_tool),
            arguments=req.arguments,
            value_spec=value_spec,
            attribute_specs=attribute_specs,
        )
        if time.monotonic() > deadline:
            return "skipped", None, ms()
        if not permitted:
            return "refused", None, ms()
        hold = await within_deadline(
            reserve_usage(
                tenant_id=tenant_id,
                agent_id=agent_id,
                tool_key=connection,
                limits=usage_limits(
                    ctx, connection=connection, tool=req.read_tool, tier="read", right="read"
                ),
            ),
            deadline,
        )
        if hold.refusal is not None:
            return "limit", None, ms()
        if time.monotonic() >= deadline:
            # Counted but not sent: give the count back, within what is
            # left (nothing: it finishes on its own, unawaited).
            try:
                await within_deadline(hold.settle(succeeded=False), deadline)
            except DeadlinePassed:
                pass
            return "skipped", None, ms()
        # Sent from here on: the count is kept, whatever happens.
        read_deadline = min(time.monotonic() + LOOKUP_TIMEOUT_S, deadline)
        output = await within_deadline(call_read(req.read_tool, dict(req.arguments)), read_deadline)
    except DeadlinePassed:
        return "timeout", None, ms()
    except Exception as exc:
        logger.warning(
            "guardrail lookup failed: %s reading %s on %s",
            type(exc).__name__,
            req.read_tool,
            connection,
        )
        return "error", None, ms()
    if not isinstance(output, str):
        return "unparseable", None, ms()
    return "ok", output, ms()


async def resolve_record_facts(
    ctx: GuardrailContext,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    connection: str,
    tool: str,
    tier: RiskTier,
    right: str,
    arguments: Mapping[str, Any],
    scopes: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
    annotations_of: AnnotationsOf,
    value_spec: Mapping[str, Any] | None,
    attribute_specs: Sequence[Mapping[str, Any]],
    call_read: ReadCaller,
) -> tuple[dict[tuple[str, str], FieldValue], list[LookupResult]]:
    """Look up every record field the call's applicable rules compare; see
    the module docstring. Returns the values by `field_key` (for
    `call_facts(record_values=...)`) and one result per check path, in plan
    order. Never raises: anything unexpected is doubt.

    A bulk call's records are read one after the other within the same
    limits: the records past them are doubt, so a rule that would loosen
    does not, and one that holds a call holds it. Their skipped reads are
    not among the results."""
    deadline = time.monotonic() + LOOKUP_BUDGET_S
    values: dict[tuple[str, str], FieldValue] = {}
    results: list[LookupResult] = []
    try:
        plan = planned_reads(
            ctx,
            connection=connection,
            tool=tool,
            tier=tier,
            right=right,
            arguments=arguments,
            config=config,
        )
    except Exception:
        return values, results

    # Results per check path, filled in plan order at the end.
    by_key: dict[tuple[str, str], LookupResult] = {}
    reads: dict[str, _Read] = {}
    for item in plan:
        try:
            req = read_request(item.path, item.arguments)
        except Exception:
            req = "error"
        if isinstance(req, ReadRequest):
            same = json.dumps([req.read_tool, req.arguments], sort_keys=True, default=repr)
            reads.setdefault(same, _Read(req, [])).paths.append(item)
            continue
        value = _NOT_APPLICABLE if req == "not_applicable" else _DOUBT
        by_key[item.key] = _result(item, value, req)

    made = 0
    for read in reads.values():
        req = read.request
        if made >= MAX_LOOKUPS_PER_CALL or time.monotonic() >= deadline:
            status: LookupStatus = "skipped"
            output: str | None = None
            duration = 0
        else:
            status, output, duration = await _one_read(
                ctx,
                read,
                tenant_id=tenant_id,
                agent_id=agent_id,
                connection=connection,
                scopes=scopes,
                config=config,
                annotations_of=annotations_of,
                value_spec=value_spec,
                attribute_specs=attribute_specs,
                call_read=call_read,
                deadline=deadline,
            )
            if status in ("ok", "timeout", "error", "unparseable"):
                made += 1
        for item in read.paths:
            value, got = _DOUBT, status
            if status == "ok" and output is not None:
                try:
                    value, got = read_value(item.path, output, req.record_id, boolean=item.boolean)
                except Exception:
                    value, got = _DOUBT, "error"
            by_key[item.key] = _result(
                item, value, got, record_id=req.record_id, duration_ms=duration
            )

    for item in plan:
        result = by_key[item.key]
        values[item.key] = result.value
        if item.index is None or result.status != "skipped":
            results.append(result)
    return values, results


async def audit_lookups(
    db: AsyncSession,
    results: Sequence[LookupResult],
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID | None,
    connection: str,
    tool: str,
) -> None:
    """One audit event per lookup, in the caller's transaction: what was
    read for which rules and how it went. Never the record, its value or the
    response: the audit is read by people the data is not released to."""
    from oc8.audit import append_event

    for result in results:
        resource: dict[str, Any] = {
            "agent_id": str(agent_id),
            "run_id": str(run_id) if run_id is not None else None,
            "connection": connection,
            "tool": tool,
            "read_tool": result.read_tool,
            "field": json.loads(result.key[1])["field"],
            "rule_ids": list(result.rule_ids),
            "status": result.status,
            "duration_ms": result.duration_ms,
        }
        await append_event(
            db,
            tenant_id=tenant_id,
            actor_type="agent",
            actor_id=agent_id,
            category="authz",
            action=LOOKUP_EVENT,
            resource=resource,
        )
