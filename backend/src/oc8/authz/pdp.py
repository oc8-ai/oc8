"""Policy Decision Point.

Pure functions over the department frame (the ceiling) and the agent narrowing
(per-agent tightening). The algebra is fixed (tech-spec §5.3):

    effective = department_frame ∩ agent_narrowing

For a tool key the frame grants, an agent narrowing may only *remove*
tools/rights or *lower* an approval threshold — never widen. `narrowing_within_frame`
enforces that at write time; `authorize_tool` enforces it again at decision
time (defense in depth).

A tool key the frame does NOT grant is a different case: an agent may still
be given that tool directly (an agent-exclusive grant, invisible to sibling
agents in the same department), since there is no frame policy to widen
beyond -- the narrowing entry simply becomes that tool's whole policy. See
`effective_tool_policies`'s second loop and `narrowing_within_frame`'s
`key not in frame_tools` branch.

Frame / narrowing JSON shape (stored on ``department.frame`` / ``agent.narrowing``):

    {
      "tools": {
        "<tool_key>": {
          "enabled": bool,
          "read": bool, "modify": bool,
          "approval_eur": int | null,  # threshold at or above which modify needs approval
          "approval_actions": ["modify", ...],  # rights and/or tool keys that always need a human
          "conditions": [  # generic "with limits" rules -- see `Condition` below
            {"attribute": "order_value", "datatype": "number", "operator": ">",
             "value": 5000, "then": "require_approval"}
          ],
          "limits": [  # usage limits -- see `UsageLimit` below
            {"tools": ["mail_send", "mail_reply"], "max": 50, "per": "day"}
          ]
        }
      },
      "kbs": ["<kb_id>", ...],
      "memory": {"department": ["read","write"], "company": ["read"]}
    }

`conditions` is deliberately generic and tool-agnostic: it does not know about
euros or Odoo. Which `attribute` names are actually evaluable for a given tool
call is a CAPA-declared concern (see `capas/manifest.py`'s
`GuardrailAttribute`), not a PDP one -- this module only ever sees an already
name-keyed `attributes` mapping (`authorize_tool_call`'s `attributes` param)
and a list of conditions to check it against. `approval_eur`/`approval_actions`
remain as they were (a numeric-threshold-only, tool-agnostic-but-narrower
mechanism); they are not being replaced or reinterpreted -- `conditions` is
the generalization new callers should reach for, kept alongside rather than
instead of, so existing saved data keeps meaning exactly what it always did.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

logger = logging.getLogger(__name__)

RIGHTS = ("read", "modify")


class Effect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    REQUIRE_APPROVAL = "require_approval"


class ConditionDatatype(StrEnum):
    """The set of value shapes a `Condition.attribute` may hold. A CAPA's
    `GuardrailAttribute` (capas/manifest.py) declares which datatype a given
    attribute name is, so the UI's operator/value picker can be built from
    that alone -- this PDP module never hardcodes what an attribute means,
    only how to compare a value against a condition once one is authored."""

    NUMBER = "number"
    STRING = "string"
    BOOLEAN = "boolean"
    ENUM = "enum"


class ConditionOperator(StrEnum):
    GT = ">"
    GTE = ">="
    LT = "<"
    LTE = "<="
    EQ = "=="
    NEQ = "!="
    IN = "in"
    NOT_IN = "not_in"


@dataclass(frozen=True)
class Condition:
    """One business rule row for the "with limits" permission state:

        IF <attribute> <operator> <value> THEN <then>

    Deliberately generic -- `attribute` is just a name (e.g. "order_value",
    "recipient_domain", "environment"); this module has no special case for
    any particular one. What attributes exist and what they mean is a CAPA
    concern (`GuardrailAttribute`); what a condition made from them decides is
    this module's concern. `datatype` is carried alongside the raw `value` so
    round-tripping through the UI/API never has to guess a stored value's
    intended type back from raw JSON.
    """

    attribute: str
    datatype: str = ConditionDatatype.NUMBER.value
    operator: str = ConditionOperator.GTE.value
    value: Any = None
    then: Effect = Effect.REQUIRE_APPROVAL

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Condition:
        raw_value = data.get("value")
        return cls(
            attribute=str(data["attribute"]),
            datatype=str(data.get("datatype", ConditionDatatype.NUMBER.value)),
            operator=str(data.get("operator", ConditionOperator.GTE.value)),
            # Lists (the "in"/"not_in" comparison set) become tuples so every
            # `Condition` -- and therefore every `ToolPolicy` -- stays
            # hashable; JSON has no tuple type, so `to_json` converts back.
            value=tuple(raw_value) if isinstance(raw_value, list) else raw_value,
            then=Effect(data.get("then", Effect.REQUIRE_APPROVAL.value)),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "attribute": self.attribute,
            "datatype": self.datatype,
            "operator": self.operator,
            "value": list(self.value) if isinstance(self.value, tuple) else self.value,
            "then": self.then.value,
        }


#: The windows a usage limit may count in: a UTC calendar day or a UTC clock
#: hour. Calendar windows, not rolling ones, so "resets at 00:00 UTC" is a
#: sentence the model and the admin can both act on.
LIMIT_PERIODS = ("day", "hour")


@dataclass(frozen=True)
class UsageLimit:
    """At most `max` calls of `tools` per `per` -- "50 mails a day". A call
    counts once it reached the tool, even if the tool reported an error.

    Counted per agent and connection (tool key), across all of the agent's
    runs and tasks, by `oc8.agent.usage_limits`. This module only carries the
    rule; the count needs the database and is taken at dispatch, after every
    other gate has let the call through, so a refused or held call never
    counts.

    `tools` keeps its declared order for the sentence the model is told;
    `key` is order-free so two levels limiting the same tools share a counter.
    """

    tools: tuple[str, ...]
    max: int
    per: str = "day"

    @property
    def cost(self) -> int:
        """How often one call counts (`CountedLimit`)."""
        return 1

    @property
    def key(self) -> str:
        return "/".join(sorted(self.tools))

    def describe(self) -> str:
        """The counted tools in words, never the counter key: a
        connection-wide limit (`*`, with `except <tool>` for the tools it
        leaves out, `guardrails.evaluate.limits_for`) reads as such."""
        if "*" not in self.tools:
            return "/".join(self.tools)
        left_out = [t.removeprefix("except ") for t in self.tools if t.startswith("except ")]
        if not left_out:
            return "every tool of this connection"
        return "every tool of this connection except " + ", ".join(left_out)

    def covers(self, tool: str) -> bool:
        # `*` counts every tool of the connection (a connection-wide rule limit).
        return "*" in self.tools or tool in self.tools

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> UsageLimit:
        if not isinstance(data, Mapping):
            raise ValueError("a usage limit is an object with tools, max and per")
        unknown = set(data) - {"tools", "max", "per"}
        if unknown:
            raise ValueError(f"a usage limit has no field(s) {sorted(unknown)}")
        raw_tools = data.get("tools")
        if not isinstance(raw_tools, (list, tuple)) or not raw_tools:
            raise ValueError("a usage limit names at least one tool")
        tools = tuple(dict.fromkeys(str(t) for t in raw_tools))
        if any(not t for t in tools):
            raise ValueError("a usage limit's tool names must not be empty")
        raw_max = data.get("max")
        if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 0:
            raise ValueError("a usage limit's max is a whole number of at least 0")
        per = str(data.get("per", "day"))
        if per not in LIMIT_PERIODS:
            raise ValueError(f"a usage limit counts per {' or '.join(LIMIT_PERIODS)}")
        return cls(tools=tools, max=raw_max, per=per)

    def to_json(self) -> dict[str, Any]:
        return {"tools": list(self.tools), "max": self.max, "per": self.per}


def _parse_limits(raw: Any) -> tuple[UsageLimit, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("limits is a list of { tools, max, per }")
    return tuple(UsageLimit.from_json(lim) for lim in raw)


_CLOSED_LOGGED: set[str] = set()


def _log_closed_once(raw: Any) -> None:
    sig = repr(raw)
    if sig in _CLOSED_LOGGED:
        return
    if len(_CLOSED_LOGGED) < 1000:
        _CLOSED_LOGGED.add(sig)
    logger.warning(
        "a stored tool policy has a malformed usage limit %r; its tool is denied until it is fixed",
        raw,
    )


@dataclass(frozen=True)
class ToolPolicy:
    enabled: bool = False
    read: bool = False
    modify: bool = False
    approval_eur: int | None = None
    #: Rights and/or tool keys that always need a human, whatever the call is
    #: worth. `approval_eur` answers "how expensive before someone checks";
    #: this answers "which actions -- or which single tool -- does nobody do
    #: unattended" -- the only question a connection without monetary values
    #: (a helpdesk, a knowledge source) can be asked. A right in this set
    #: (e.g. "send") gates every tool that grants it; a tool key (e.g.
    #: "post_message") gates only that tool, leaving other tools sharing the
    #: same right alone -- the precision `only` gives to surface, applied to
    #: approval.
    approval_actions: frozenset[str] = frozenset()
    #: Generic "with limits" rules, evaluated in order by `evaluate_conditions`
    #: (first match wins). Additive alongside `approval_eur`/`approval_actions`,
    #: not a replacement -- see the module docstring. Kept alongside `only`,
    #: `approval_actions` etc. as a tighten-only field: `effective_tool_policies`
    #: unions a frame's and a narrowing's conditions rather than intersecting,
    #: same as `approval_actions`, because a narrowing can only ever add a
    #: rule, never drop one the frame set.
    conditions: tuple[Condition, ...] = ()
    #: When set, the ONLY tool names this connection may offer. None means all.
    #:
    #: A ceiling has always been about rights; this makes it about surface too,
    #: and for a reason we measured. Connecting a second system took the tool
    #: list from 14 to 35, and the model stopped working: it looped on the same
    #: lookup instead of proceeding. Most of those tools were ones the
    #: department never uses -- a bridge exposes everything its software can do,
    #: which is not the same as everything this department should see.
    #:
    #: It is also the tighter grant. "May write to the issue tracker" and "may
    #: merge pull requests and push commits" were the same permission before.
    only: frozenset[str] | None = None
    # The McpConnection (a Credential-backed login) this tool key's agent has
    # been assigned, or None if unassigned -- agent tool login selection
    # design. Frame-level policies never set this (a department default has
    # no login of its own); only agent-level narrowing does.
    connection_id: str | None = None
    #: Usage limits ("at most 50 mail_send a day") -- see `UsageLimit`. A
    #: tighten-only field like `conditions`: `effective_tool_policies` unions a
    #: frame's and a narrowing's limits, so an agent can add one but never
    #: drop one its department set.
    limits: tuple[UsageLimit, ...] = ()

    @classmethod
    def from_json(cls, data: dict[str, Any] | None, *, strict: bool = False) -> ToolPolicy:
        """The stored policy. A malformed usage limit raises with `strict`
        (every write path: refuse it with a 422) and otherwise CLOSES this one
        policy -- a disabled tool, logged once -- so a bad row already stored
        denies its own tool key instead of failing every run that reads it."""
        if not data:
            return cls()
        raw_only = data.get("only")
        raw_actions = data.get("approval_actions")
        raw_conditions = data.get("conditions")
        try:
            limits = _parse_limits(data.get("limits"))
        except ValueError:
            if strict:
                raise
            _log_closed_once(data.get("limits"))
            return cls()
        return cls(
            limits=limits,
            enabled=bool(data.get("enabled", False)),
            read=bool(data.get("read", False)),
            modify=bool(data.get("modify", False)),
            approval_eur=data.get("approval_eur"),
            approval_actions=frozenset(str(a) for a in raw_actions) if raw_actions else frozenset(),
            only=frozenset(str(t) for t in raw_only) if raw_only else None,
            connection_id=data.get("connection_id"),
            conditions=tuple(Condition.from_json(c) for c in raw_conditions)
            if raw_conditions
            else (),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "read": self.read,
            "modify": self.modify,
            "approval_eur": self.approval_eur,
            "approval_actions": sorted(self.approval_actions),
            "only": sorted(self.only) if self.only is not None else None,
            "connection_id": self.connection_id,
            "conditions": [c.to_json() for c in self.conditions],
            "limits": [lim.to_json() for lim in self.limits],
        }

    def has_right(self, action: str) -> bool:
        return bool(getattr(self, action, False))

    def offers(self, tool: str) -> bool:
        """Whether this connection may expose `tool` at all."""
        return self.only is None or tool in self.only


#: `Decision.reason_code` of the frame's DENY for a CORE tool that has no
#: branch of its own in `authorize`: decided against the run's bound
#: connection, which the tool does not belong to. The verdict says nothing
#: about the tool, so a reading core tool still runs under it -- and under no
#: other denial (see `execute_control_tool`).
NOT_THIS_CONNECTION = "not_this_connection"


@dataclass(frozen=True)
class Decision:
    effect: Effect
    reason: str = ""
    #: A stable, translatable identifier for WHY this decision was made --
    #: e.g. "condition_matched", "always_requires_approval",
    #: "value_threshold_exceeded" -- alongside `context`, the structured
    #: parameters an i18n template needs to render `reason` as a real
    #: sentence for a human approver ("Lennart may confirm sales orders
    #: autonomously up to €5,000. This order is €12,480.") instead of
    #: showing `reason`'s raw, un-i18n'd English string verbatim (today's
    #: approval-pane behaviour, kept as the fallback for any reason that
    #: predates this field or any DENY path that never set one -- see
    #: `approvals/service.py`'s own docstring on `detail`). On a DENY, only
    #: the four frame denials of `authorize_tool_call` set one
    #: ("connection_not_in_frame", "connection_disabled", "right_not_granted",
    #: "tool_not_in_frame"); every other DENY stays free text only.
    reason_code: str | None = None
    context: dict[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.effect is Effect.ALLOW


def _tools(frame: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return frame.get("tools", {}) if frame else {}


def frame_is_closed(frame: dict[str, Any] | None) -> bool:
    """A closed frame (a personal department's, `departments.personal.
    personal_frame`) grants only the tools it lists: a narrowing key it lacks
    is not an agent-exclusive grant, it grants nothing."""
    return bool(frame) and (frame or {}).get("closed") is True


def frame_allows_key(frame: dict[str, Any] | None, key: str) -> bool:
    """Whether an agent's narrowing may take effect for `key` under this frame:
    always, except on a closed frame that does not list it. The one rule the PDP
    and the runtime's connection resolution share."""
    return not frame_is_closed(frame) or key in _tools(frame or {})


def effective_tool_policies(
    frame: dict[str, Any],
    narrowing: dict[str, Any],
) -> dict[str, ToolPolicy]:
    """§5.3's intersection, with frame and narrowing terms.

        effective = frame ∩ narrowing

    The frame and the narrowing intersect: each can only tighten, never widen.
    A tool the frame withholds cannot be granted by the narrowing; a right the
    frame denies cannot be granted by the narrowing. The intersection is taken
    rather than the union, for the same reason `narrower_surface` gives.
    """
    frame_tools = _tools(frame)
    narrow_tools = _tools(narrowing)
    out: dict[str, ToolPolicy] = {}
    for key, raw in frame_tools.items():
        f = ToolPolicy.from_json(raw)
        n = narrow_tools.get(key)
        no = ToolPolicy.from_json(n) if n is not None else None
        out[key] = ToolPolicy(
            enabled=f.enabled and (no.enabled if no else True),
            read=f.read and (no.read if no else True),
            modify=f.modify and (no.modify if no else True),
            approval_eur=min_threshold(f.approval_eur, no.approval_eur if no else None),
            approval_actions=f.approval_actions | (no.approval_actions if no else frozenset()),
            only=narrower_surface(f.only, no.only if no else None),
            # Narrowing-only, unlike every field above: a `connection_id` pin
            # is an AGENT-level login selection (Task 4/6, agent tool login
            # selection design) with no frame-level counterpart to intersect
            # against -- a department default has no login of its own. So
            # this passes through from the narrowing term alone; there is no
            # `f.connection_id` to consider.
            connection_id=no.connection_id if no else None,
            # Union, same reasoning as `approval_actions`: a narrowing may add
            # a stricter rule the frame never set, but cannot drop one the
            # frame did -- so the effective rule set is everything either
            # level named, not just what both agree on.
            conditions=f.conditions + (no.conditions if no else ()),
            # Union, like `conditions`: an agent may count tighter, never
            # stop counting what its department counts.
            limits=merge_limits(f.limits, no.limits if no else ()),
        )
    # Agent-exclusive grants: a narrowing key with no frame counterpart at
    # all. There is nothing to intersect against, so the narrowing term IS
    # the policy outright. `narrowing_within_frame` is what allows this key to
    # reach here in the first place (its `key not in frame_tools` branch no
    # longer flags it); this loop is where that grant actually takes effect.
    # A CLOSED frame (a personal department's, `departments.personal.
    # personal_frame`) has no such grants: a key it lacks grants nothing, so a
    # pinned or drafted narrowing written before the frame tightened is inert.
    for key, raw in narrow_tools.items():
        if key in frame_tools or not frame_allows_key(frame, key):
            continue
        exclusive = ToolPolicy.from_json(raw)
        out[key] = ToolPolicy(
            enabled=exclusive.enabled,
            read=exclusive.read,
            modify=exclusive.modify,
            approval_eur=exclusive.approval_eur,
            approval_actions=exclusive.approval_actions,
            only=exclusive.only,
            connection_id=exclusive.connection_id,
            conditions=exclusive.conditions,
            limits=exclusive.limits,
        )
    return out


def narrower_surface(
    frame_only: frozenset[str] | None, narrow_only: frozenset[str] | None
) -> frozenset[str] | None:
    """An agent may only ever tighten the surface, never widen it.

    Naming a tool the frame withholds must not grant it -- same rule as every
    other field here, and the reason the intersection is taken rather than the
    union.
    """
    if frame_only is None:
        return narrow_only
    if narrow_only is None:
        return frame_only
    return frame_only & narrow_only


def min_threshold(frame_eur: int | None, narrow_eur: int | None) -> int | None:
    # A lower threshold is stricter; None means "no threshold" (least strict).
    if frame_eur is None:
        return narrow_eur
    if narrow_eur is None:
        return frame_eur
    return min(frame_eur, narrow_eur)


#: Ordered narrowest-first. A future "company"/org-wide tier slots in
#: between "department" and "capa_default" -- `tool_policy_source` walks an
#: ordered list built from this shape rather than assuming exactly two
#: levels, so adding one is an extra entry in that walk, not a rewrite of it.
PROVENANCE_LEVELS: tuple[str, ...] = ("agent", "department", "capa_default")


def tool_policy_source(
    key: str,
    *,
    frame: dict[str, Any],
    capa_defaults: dict[str, Any] | None,
    narrowing_overridden_keys: Sequence[str] | frozenset[str],
) -> str:
    """Which level a tool policy key's effective value actually came from --
    the guardrails UX Source column (design: OC8 Guardrails UX spec
    §"Source"). Walks `PROVENANCE_LEVELS` narrowest-first as an ordered list
    of `(level, is_customized_at_this_level)` pairs and returns the first
    level found customized; falls through to the broadest level if none was.

    "Customized" means something different at each level -- an agent's is an
    explicit override flag, a department's is a diff against its own
    captured default -- so each level's own test is spelled out once, in
    `PROVENANCE_LEVELS` order, rather than one generic test applied
    identically at every level. Inserting a `company` level between
    "department" and "capa_default" later means adding one more `(label,
    customized)` pair to this list (plus, if needed, changing what
    "department" diffs against) -- it does not touch how "agent" is decided
    or how callers use this function's return value.

    `capa_defaults=None` (see `Department.frame_capa_defaults`'s own
    docstring) means this department has no captured default at all -- a
    hand-created department, or one that predates that column -- so nothing
    below "department" is ever reachable: every key not agent-overridden
    reports "department".
    """
    levels: list[tuple[str, bool]] = [
        ("agent", key in narrowing_overridden_keys),
        (
            "department",
            capa_defaults is None or _tools(frame).get(key) != _tools(capa_defaults).get(key),
        ),
    ]
    for label, customized in levels:
        if customized:
            return label
    return "capa_default"


#: An attribute the call has, with a value nobody can read (a record a write
#: deletes along the way): it matches every condition that asks or refuses.
UNKNOWN: Final = object()


def _condition_matches(condition: Condition, attributes: Mapping[str, Any]) -> bool:
    if condition.attribute not in attributes:
        # An attribute this call never produced (e.g. a condition written for
        # an action that doesn't extract it) cannot match -- fail toward "no
        # rule fired" here; the caller's own DENY-by-default checks already
        # covered whether the call is permitted at all.
        return False
    actual = attributes[condition.attribute]
    if actual is UNKNOWN:
        return condition.then is not Effect.ALLOW
    expected = condition.value
    try:
        if condition.operator == ConditionOperator.GT:
            return bool(actual > expected)
        if condition.operator == ConditionOperator.GTE:
            return bool(actual >= expected)
        if condition.operator == ConditionOperator.LT:
            return bool(actual < expected)
        if condition.operator == ConditionOperator.LTE:
            return bool(actual <= expected)
        if condition.operator == ConditionOperator.EQ:
            return bool(actual == expected)
        if condition.operator == ConditionOperator.NEQ:
            return bool(actual != expected)
        if condition.operator == ConditionOperator.IN:
            return actual in expected
        if condition.operator == ConditionOperator.NOT_IN:
            return actual not in expected
    except TypeError:
        # Comparing incompatible types (e.g. a string against a number because
        # the attribute's real value drifted from what the condition expects)
        # is a data problem, not a match -- never raise out of a policy check.
        return False
    logger.warning(
        "unknown condition operator %r on attribute %r", condition.operator, condition.attribute
    )
    return False


def evaluate_conditions(
    conditions: Sequence[Condition], attributes: Mapping[str, Any]
) -> Decision | None:
    """The generic "with limits" resolver: first condition whose `attribute`
    is present in `attributes` and whose `operator`/`value` matches wins;
    returns None if nothing matched (falls through to plain ALLOW at the
    caller). Deliberately knows nothing about euros, Odoo, or any other
    domain concept -- see the module docstring and `Condition`."""
    for condition in conditions:
        if _condition_matches(condition, attributes):
            actual = attributes.get(condition.attribute)
            reason = f"condition '{condition.attribute} {condition.operator} {condition.value!r}'"
            return Decision(
                condition.then,
                f"{reason} matched",
                reason_code="condition_matched",
                context={
                    "attribute": condition.attribute,
                    "operator": condition.operator,
                    "threshold": condition.value,
                    "actual": None if actual is UNKNOWN else actual,
                },
            )
    return None


def authorize_tool(
    frame: dict[str, Any],
    narrowing: dict[str, Any],
    *,
    tool_key: str,
    action: str,
    value_eur: float | None = None,
) -> Decision:
    """Authorize a single tool action against the effective policy.

    NOT the runtime's gate -- `authorize_tool_call` below is, reached from
    `agent/engine.py` and `api/mcp_gateway.py`. This one exists because it asks
    a genuinely different question and cannot be reduced to a call to the other
    without changing what either answers:

    - It takes `frame`/`narrowing` directly and resolves them itself via
      `effective_tool_policies`, where `authorize_tool_call` takes an
      already-resolved `policies` mapping (its caller does that resolution
      once per run, not once per call).
    - `tool_key` does double duty here: it is both the policy's lookup key
      AND, for `approval_actions`' tool-name case, the tool identity itself.
      `authorize_tool_call` keeps those separate (`connection_key` vs. `tool`)
      because a connection and the specific MCP tool it exposes are not the
      same string -- an "odoo" connection's `only` list names tools like
      `res_partner_read`, not "odoo". Passing `tool_key` as `tool` here would
      wrongly run it through `policy.offers()`, which this function never
      checks at all.
    - It has no `extra_thresholds`: the skill guardrail and per-agent
      threshold that `authorize_tool_call` folds in have no equivalent input
      here.

    Kept for the semantics it pins down (and the test suite that encodes
    them) rather than deleted; if a caller needs the live runtime path, use
    `authorize_tool_call`.
    """
    if action not in RIGHTS:
        return Decision(Effect.DENY, f"unknown action '{action}'")
    eff = effective_tool_policies(frame, narrowing).get(tool_key)
    if eff is None or not eff.enabled:
        return Decision(Effect.DENY, f"tool '{tool_key}' not enabled for this agent")
    if not eff.has_right(action):
        # Deliberately BEFORE the approval check below: an action the policy
        # does not grant at all is denied, not sent to a human. Listing it in
        # `approval_actions` cannot resurrect it -- there is nothing to approve.
        return Decision(Effect.DENY, f"action '{action}' not permitted on '{tool_key}'")
    if action in eff.approval_actions or tool_key in eff.approval_actions:
        # Wins over the euro threshold below: an operator who asked for a
        # human on every action of this kind (or on this specific tool) has
        # already answered the question the threshold would ask, so the
        # value is never compared. `approval_actions` may name a right
        # (gates every tool granting it) or a tool key (gates only that
        # tool, leaving others that share the right alone).
        reason = (
            f"'{action}' always needs approval on '{tool_key}'"
            if action in eff.approval_actions
            else f"'{tool_key}' always needs approval"
        )
        return Decision(Effect.REQUIRE_APPROVAL, reason)
    if action == "modify" and eff.approval_eur is not None:
        # See authorize_tool_call: an unreadable value counts as zero, so a
        # threshold of €0 means "a human decides every modify".
        effective_value = value_eur if value_eur is not None else 0.0
        if effective_value >= eff.approval_eur:
            return Decision(
                Effect.REQUIRE_APPROVAL,
                f"value €{value_eur:g} meets approval threshold €{eff.approval_eur}"
                if value_eur is not None
                else f"every modify needs approval (threshold €{eff.approval_eur})",
            )
    return Decision(Effect.ALLOW)


_DEFAULT_CLEARED_CLASSES = frozenset({"public", "internal", "confidential"})


def effective_cleared_classes(frame: dict[str, Any]) -> frozenset[str]:
    """The classifications this department's agents may retrieve
    (tech-spec §5.3/§11.5), from frame.cleared_classes. Defaults to
    everything except 'restricted' when unset — no breaking change for
    existing data (KB/chunk default classification is 'internal')."""
    if not frame or "cleared_classes" not in frame:
        return _DEFAULT_CLEARED_CLASSES
    return frozenset(frame["cleared_classes"])


def classification_rule(
    resource_classification: str, cleared_classes: frozenset[str], model_locality: str
) -> Decision:
    """§5.3 step 1 / the §11.5 access-scoping rule, as a reusable pure
    function: DENY if the resource's classification isn't cleared for this
    department; DENY if it's 'restricted' and the model isn't local."""
    if resource_classification not in cleared_classes:
        return Decision(Effect.DENY, f"classification '{resource_classification}' not cleared")
    if resource_classification == "restricted" and model_locality != "local":
        return Decision(Effect.DENY, "restricted classification requires a local model")
    return Decision(Effect.ALLOW)


@dataclass
class SubsetViolation:
    tool_key: str
    reason: str


def narrowing_within_frame(
    frame: dict[str, Any], narrowing: dict[str, Any]
) -> list[SubsetViolation]:
    """Return violations where the narrowing widens a FRAME tool beyond what
    the frame grants (empty = ok). A key absent from the frame entirely is
    not a violation -- it's an agent-exclusive grant (see module docstring
    and `effective_tool_policies`'s second loop), which has no frame policy
    to widen beyond."""
    frame_tools = _tools(frame)
    violations: list[SubsetViolation] = []
    for key, raw in _tools(narrowing).items():
        if key not in frame_tools:
            continue
        # The narrowing being written is held to the strict parse; the stored
        # frame is read as the runtime reads it.
        n = ToolPolicy.from_json(raw, strict=True)
        f = ToolPolicy.from_json(frame_tools.get(key))
        if n.enabled and not f.enabled:
            violations.append(SubsetViolation(key, "tool disabled in department frame"))
        for right in RIGHTS:
            if getattr(n, right) and not getattr(f, right):
                violations.append(SubsetViolation(key, f"'{right}' not granted by frame"))
        if (
            f.approval_eur is not None
            and n.approval_eur is not None
            and n.approval_eur > f.approval_eur
        ):
            violations.append(SubsetViolation(key, "approval threshold higher (looser) than frame"))
        if f.approval_eur is not None and n.approval_eur is None:
            violations.append(SubsetViolation(key, "narrowing removes a frame approval threshold"))
        # A narrowing may tighten a limit, never loosen it: the tighter max is
        # the one counted (`merge_limits`), so a higher one here would show an
        # admin a number nobody enforces.
        frame_limits = {(lim.key, lim.per): lim for lim in f.limits}
        for lim in n.limits:
            ceiling = frame_limits.get((lim.key, lim.per))
            if ceiling is not None and lim.max > ceiling.max:
                violations.append(
                    SubsetViolation(
                        key,
                        f"The department allows at most {ceiling.max} per {ceiling.per} "
                        f"for {ceiling.describe()}",
                    )
                )
    return violations


@dataclass
class MissingRequirement:
    kind: str  # "tool" | "kb"
    key: str
    reason: str


def missing_skill_requirements(
    frame: dict[str, Any],
    narrowing: dict[str, Any],
    requires: dict[str, Any],
    granted_kb_ids: set[str] | None = None,
) -> list[MissingRequirement]:
    """A skill can be assigned only if requires ⊆ effective(agent) (tech-spec §6.5)."""
    eff = effective_tool_policies(frame, narrowing)
    granted_kb_ids = granted_kb_ids or set()
    missing: list[MissingRequirement] = []
    for req in requires.get("tools", []):
        key = str(req.get("tool") if isinstance(req, dict) else req)
        rights = req.get("rights", ["read"]) if isinstance(req, dict) else ["read"]
        pol = eff.get(key)
        if pol is None or not pol.enabled:
            missing.append(MissingRequirement("tool", key, f"'{key}' not enabled"))
            continue
        for right in rights:
            if not pol.has_right(right):
                missing.append(MissingRequirement("tool", key, f"'{right}' on '{key}' not granted"))
    for req in requires.get("kbs", []):
        key = str(req.get("kb_ref") if isinstance(req, dict) else req)
        if key not in granted_kb_ids:
            missing.append(MissingRequirement("kb", key, f"KB '{key}' not granted"))
    return missing


def required_right(tool_name: str, scopes: Mapping[str, Any] | None) -> str:
    """Classify a tool call as read / modify.

    `scopes` is the connection's classification, e.g.
    `{"read": ["fs_read"], "modify": ["send_email"]}`. Anything unlisted requires
    `modify` -- fail-closed, so an unknown tool is treated as the more dangerous
    case rather than waved through.
    """
    if not scopes:
        return "modify"
    # A tool listed under both rights is the more dangerous one, whatever
    # order the lists come in.
    modify = scopes.get("modify")
    if isinstance(modify, (list, tuple)) and tool_name in modify:
        return "modify"
    for right in RIGHTS:
        names = scopes.get(right)
        if isinstance(names, (list, tuple)) and tool_name in names:
            return right
    return "modify"


def classifies(tool_name: str, scopes: Mapping[str, Any] | None) -> bool:
    """Whether the connection's classification lists `tool_name` under any
    right -- `required_right` then follows the declaration, not the
    fail-closed default for an unlisted tool."""
    if not isinstance(scopes, Mapping):
        return False
    return any(
        isinstance(names, (list, tuple)) and tool_name in names
        for names in (scopes.get(right) for right in RIGHTS)
    )


def frame_denial(
    policies: Mapping[str, ToolPolicy],
    *,
    connection_key: str | None,
    right: str,
    tool: str | None,
) -> Decision | None:
    """The frame's own DENY for a tool call, or None when the frame permits it.

    The part of `authorize_tool_call` that does not depend on the call's
    arguments: is the connection granted and switched on, does it grant the
    tool's right, is the tool on its surface (`only`, already narrowed by the
    agent). `offers_tool` asks exactly this, so what a model is offered and
    what the gate lets through cannot drift apart.
    """
    if connection_key is None:
        return Decision(Effect.DENY, "no tool connection bound to this run")
    if right not in RIGHTS:
        return Decision(Effect.DENY, f"unknown right {right!r}")
    # The four frame denials name themselves (`reason_code`) and their terms:
    # the run records them so the person learns WHICH tool the frame withholds
    # and where it is allowed (oc8.connections.tool_denied). Only that -- the
    # decision and its reason text are what they always were.
    terms = {"connection": connection_key, "tool": tool, "right": right}
    policy = policies.get(connection_key)
    if policy is None:
        return Decision(
            Effect.DENY,
            f"no grant for {connection_key!r} in this frame",
            reason_code="connection_not_in_frame",
            context=terms,
        )
    if not policy.enabled:
        return Decision(
            Effect.DENY,
            f"{connection_key!r} is disabled in this frame",
            reason_code="connection_disabled",
            context=terms,
        )
    if not getattr(policy, right, False):
        return Decision(
            Effect.DENY,
            f"{connection_key!r} does not grant {right!r}",
            reason_code="right_not_granted",
            context=terms,
        )
    if tool is not None and not policy.offers(tool):
        return Decision(
            Effect.DENY,
            f"{connection_key!r} does not grant the tool {tool!r} in this frame",
            reason_code="tool_not_in_frame",
            context=terms,
        )
    return None


def merge_limits(*groups: tuple[UsageLimit, ...]) -> tuple[UsageLimit, ...]:
    """The union of several policies' limits, one per counted window: the
    same tools and period (in any order) is ONE counter, so it appears once,
    with the tightest `max` -- a narrowing may tighten a frame's limit, never
    loosen it, and repeating it must not count each call twice."""
    merged: dict[tuple[str, str], UsageLimit] = {}
    for group in groups:
        for lim in group:
            seen = merged.get((lim.key, lim.per))
            if seen is None:
                merged[(lim.key, lim.per)] = lim
            elif lim.max < seen.max:
                merged[(lim.key, lim.per)] = UsageLimit(tools=seen.tools, max=lim.max, per=seen.per)
    return tuple(merged.values())


def usage_limits_for(policy: ToolPolicy | None, tool: str) -> tuple[UsageLimit, ...]:
    """The usage limits that count a call of `tool` under `policy`."""
    if policy is None:
        return ()
    return merge_limits(tuple(lim for lim in policy.limits if lim.covers(tool)))


def has_usage_limit(
    policies: Mapping[str, ToolPolicy], *, connection_key: str | None, tool: str
) -> bool:
    """Whether a call is counted at all. A counted call is never prefetched in a
    parallel read batch: the count is taken at dispatch, one call at a time."""
    if connection_key is None:
        return False
    return bool(usage_limits_for(policies.get(connection_key), tool))


def offers_tool(
    policies: Mapping[str, ToolPolicy],
    *,
    connection_key: str | None,
    tool: str,
    scopes: Mapping[str, Any] | None,
) -> bool:
    """Whether a connection's tool may be OFFERED to the model at all.

    One rule for offer and authorise: a tool is offered exactly when
    `authorize_tool_call` would not deny it on frame grounds -- the connection
    granted and enabled, the tool's right (`required_right` over the
    manifest's `scopes`, unlisted = modify) granted, the tool on the effective
    `only` surface. A tool that needs approval is still offered: it is
    allowed, with a human in the loop. Offering a tool the gate always refuses
    only spends the model's steps on denials (observed live 2026-11-13: an
    office agent offered every mail_*/teams_* tool its department's `only`
    withholds).

    The gate stays the authority at call time; this only stops the offer
    leaking.
    """
    right = required_right(tool, scopes)
    return frame_denial(policies, connection_key=connection_key, right=right, tool=tool) is None


def reachable_connections(policies: Mapping[str, ToolPolicy]) -> list[str]:
    """The connections whose tools can be offered at all, sorted.

    For the run context's "Systems you can reach": a connection switched off,
    granting no right, or narrowed to an empty surface offers nothing, so
    naming it only invites the model to look for tools it will never get.
    """
    return sorted(
        key
        for key, policy in policies.items()
        if policy.enabled
        and any(policy.has_right(right) for right in RIGHTS)
        and (policy.only is None or bool(policy.only))
    )


def authorize_tool_call(
    *,
    policies: Mapping[str, ToolPolicy],
    connection_key: str | None,
    right: str,
    value: float | None,
    extra_thresholds: Sequence[float | None] = (),
    tool: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> Decision:
    """Decide a tool call against the department frame (§5.3).

    `extra_thresholds` carries the agent's own `approval_value_eur` and any
    active skill guardrail; the strictest (lowest non-null) of those and the
    policy's own `approval_eur` governs.

    `attributes` is the generic, CAPA-declared-name-keyed sibling of `value`
    (e.g. `{"order_value": 12480, "customer_type": "wholesale"}`), checked
    against `policy.conditions` via `evaluate_conditions`. It is additive
    alongside `value`/`extra_thresholds`, not a replacement for them -- a
    connection with no conditions authored behaves exactly as before.

    `tool` is checked against the frame's surface (`only`) where one is set.
    Withholding a tool from the advertised list is not enough on its own: a
    model that has seen the name once, in an earlier run or a mission, will
    call it anyway, and a grant that only hides is not a grant that holds.

    THE live gate: this is what `agent/engine.py` and `api/mcp_gateway.py`
    call for every real tool call. `authorize_tool` above answers a related
    but distinct question over a raw frame/narrowing pair with a single
    conflated `tool_key`; see the comment on it for why the two do not
    collapse into one function.
    """
    denied = frame_denial(policies, connection_key=connection_key, right=right, tool=tool)
    if denied is not None:
        return denied
    # Both present: `frame_denial` denies a missing connection or policy.
    policy = policies[connection_key or ""]

    if right in policy.approval_actions or (tool is not None and tool in policy.approval_actions):
        # Deliberately AFTER every DENY check above and BEFORE the euro
        # threshold below -- same ordering and the same reasoning as
        # `authorize_tool`. An action or tool this frame does not grant at
        # all was already denied above; there is nothing to send to a human
        # in something that is not permitted. And once we know it IS
        # permitted, `approval_actions` wins over `approval_eur`/
        # `extra_thresholds` without comparing the value at all: an operator
        # who asked for a human on every action of this kind (or on this one
        # tool) has already answered the question a threshold would ask.
        # `approval_actions` may name a right (gates every tool granting it)
        # or a tool name (gates only that tool, leaving others sharing the
        # right alone).
        reason = (
            f"{right!r} always needs approval on {connection_key!r}"
            if right in policy.approval_actions
            else f"{tool!r} always needs approval"
        )
        return Decision(
            Effect.REQUIRE_APPROVAL,
            reason,
            reason_code="always_requires_approval",
            context={"right": right, "tool": tool, "connection": connection_key},
        )

    if policy.conditions:
        condition_decision = evaluate_conditions(policy.conditions, attributes or {})
        if condition_decision is not None:
            return condition_decision

    thresholds = [t for t in (policy.approval_eur, *extra_thresholds) if t is not None]
    if thresholds:
        strictest = min(float(t) for t in thresholds)
        # An unreadable value counts as ZERO, not as "exempt". Otherwise every
        # action without a price -- a reply to a customer, a status change --
        # bypasses approval no matter what the frame says, and a threshold of €0
        # ("a human decides every outward action") cannot be expressed at all.
        # A positive threshold is unaffected: 0 is under it, as before.
        if (value if value is not None else 0.0) >= strictest:
            return Decision(
                Effect.REQUIRE_APPROVAL,
                f"value €{value:g} meets threshold €{strictest:g}"
                if value is not None
                else f"every action needs approval (threshold €{strictest:g})",
                reason_code="value_threshold_exceeded",
                context={"threshold": strictest, "actual": value if value is not None else 0.0},
            )
    return Decision(Effect.ALLOW)
