"""FROZEN: the guardrail decision as it stood before rules (2026-12-08).

A copy of the old per-call decision, kept as the reference the migration to
rules is measured against: `oc8.authz.pdp.effective_tool_policies` and
`authorize_tool_call` (frame ∩ narrowing, approval actions, conditions, euro
thresholds) and `oc8.agent.harness.stages.b_approval.posture` (autonomy and
`b5_grants`), which ran on an ALLOW. The originals are deleted once the
runtimes read rules, so this module imports none of them. Do not edit it to
follow later code: it is what "never looser than before" means.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

RIGHTS = ("read", "modify")

ALLOW, APPROVAL, DENY = 0, 1, 2


@dataclass(frozen=True)
class Condition:
    attribute: str
    operator: str
    value: Any
    then: str


@dataclass(frozen=True)
class Limit:
    tools: tuple[str, ...]
    max: int
    per: str

    @property
    def key(self) -> str:
        return "/".join(sorted(self.tools))


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    read: bool = False
    modify: bool = False
    approval_eur: float | None = None
    approval_actions: frozenset[str] = frozenset()
    conditions: tuple[Condition, ...] = ()
    only: frozenset[str] | None = None
    limits: tuple[Limit, ...] = ()


def _limits(raw: Any) -> tuple[Limit, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("limits")
    out = []
    for lim in raw:
        if not isinstance(lim, Mapping) or set(lim) - {"tools", "max", "per"}:
            raise ValueError("limit")
        tools = lim.get("tools")
        if not isinstance(tools, list | tuple) or not tools:
            raise ValueError("tools")
        names = tuple(dict.fromkeys(str(t) for t in tools))
        if any(not t for t in names):
            raise ValueError("tool")
        mx = lim.get("max")
        if isinstance(mx, bool) or not isinstance(mx, int) or mx < 0:
            raise ValueError("max")
        per = str(lim.get("per", "day"))
        if per not in ("day", "hour"):
            raise ValueError("per")
        out.append(Limit(names, mx, per))
    return tuple(out)


def policy(data: Mapping[str, Any] | None) -> Policy:
    if not data:
        return Policy()
    try:
        limits = _limits(data.get("limits"))
    except ValueError:
        return Policy()  # a malformed limit closes its policy
    actions = data.get("approval_actions")
    only = data.get("only")
    conditions = data.get("conditions")
    return Policy(
        enabled=bool(data.get("enabled", False)),
        read=bool(data.get("read", False)),
        modify=bool(data.get("modify", False)),
        approval_eur=data.get("approval_eur"),
        approval_actions=frozenset(str(a) for a in actions) if actions else frozenset(),
        only=frozenset(str(t) for t in only) if only else None,
        conditions=tuple(
            Condition(
                attribute=str(c["attribute"]),
                operator=str(c.get("operator", ">=")),
                value=tuple(c["value"]) if isinstance(c.get("value"), list) else c.get("value"),
                then=str(c.get("then", "require_approval")),
            )
            for c in conditions
        )
        if conditions
        else (),
        limits=limits,
    )


def _tools(frame: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return (frame or {}).get("tools", {}) if frame else {}


def frame_is_closed(frame: Mapping[str, Any] | None) -> bool:
    return bool(frame) and (frame or {}).get("closed") is True


def _min(a: float | None, b: float | None) -> float | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


def merge_limits(*groups: tuple[Limit, ...]) -> tuple[Limit, ...]:
    merged: dict[tuple[str, str], Limit] = {}
    for group in groups:
        for lim in group:
            seen = merged.get((lim.key, lim.per))
            if seen is None:
                merged[(lim.key, lim.per)] = lim
            elif lim.max < seen.max:
                merged[(lim.key, lim.per)] = Limit(seen.tools, lim.max, seen.per)
    return tuple(merged.values())


def effective(frame: Mapping[str, Any], narrowing: Mapping[str, Any]) -> dict[str, Policy]:
    frame_tools = _tools(frame)
    narrow_tools = _tools(narrowing)
    out: dict[str, Policy] = {}
    for key, raw in frame_tools.items():
        f = policy(raw)
        n = narrow_tools.get(key)
        no = policy(n) if n is not None else None
        if no is None:
            only = f.only
        elif f.only is None:
            only = no.only
        elif no.only is None:
            only = f.only
        else:
            only = f.only & no.only
        out[key] = Policy(
            enabled=f.enabled and (no.enabled if no else True),
            read=f.read and (no.read if no else True),
            modify=f.modify and (no.modify if no else True),
            approval_eur=_min(f.approval_eur, no.approval_eur if no else None),
            approval_actions=f.approval_actions | (no.approval_actions if no else frozenset()),
            conditions=f.conditions + (no.conditions if no else ()),
            only=only,
            limits=merge_limits(f.limits, no.limits if no else ()),
        )
    for key, raw in narrow_tools.items():
        if key in frame_tools or frame_is_closed(frame):
            continue
        out[key] = policy(raw)
    return out


def _matches(c: Condition, attributes: Mapping[str, Any]) -> bool:
    if c.attribute not in attributes:
        return False
    actual = attributes[c.attribute]
    expected = c.value
    try:
        if c.operator == ">":
            return bool(actual > expected)
        if c.operator == ">=":
            return bool(actual >= expected)
        if c.operator == "<":
            return bool(actual < expected)
        if c.operator == "<=":
            return bool(actual <= expected)
        if c.operator == "==":
            return bool(actual == expected)
        if c.operator == "!=":
            return bool(actual != expected)
        if c.operator == "in":
            return actual in expected
        if c.operator == "not_in":
            return actual not in expected
    except TypeError:
        return False
    return False


def authorize(
    policies: Mapping[str, Policy],
    *,
    connection: str,
    right: str,
    tool: str,
    value: float | None,
    attributes: Mapping[str, Any],
    extra_thresholds: Sequence[float | None] = (),
) -> int:
    """`authorize_tool_call`: ALLOW, APPROVAL or DENY."""
    if right not in RIGHTS:
        return DENY
    p = policies.get(connection)
    if p is None or not p.enabled or not getattr(p, right):
        return DENY
    if p.only is not None and tool not in p.only:
        return DENY
    if right in p.approval_actions or tool in p.approval_actions:
        return APPROVAL
    for c in p.conditions:
        if _matches(c, attributes):
            return {"allow": ALLOW, "deny": DENY}.get(c.then, APPROVAL)
    thresholds = [t for t in (p.approval_eur, *extra_thresholds) if t is not None]
    if thresholds and (value if value is not None else 0.0) >= min(float(t) for t in thresholds):
        return APPROVAL
    return ALLOW


def autonomy_of(definition: Mapping[str, Any] | None) -> str:
    raw = (definition or {}).get("autonomy", "default")
    return raw if raw in {"conservative", "default", "autonomous"} else "default"


def grants_of(definition: Mapping[str, Any] | None) -> list[str]:
    raw = (definition or {}).get("b5_grants")
    return [str(t) for t in raw] if isinstance(raw, list) else []


def posture(tier: str, autonomy: str, *, granted: bool) -> int:
    """`b_approval.posture` without the Copilot's `always_ask_writes`."""
    if tier == "read":
        return ALLOW
    if autonomy == "conservative":
        return APPROVAL
    if tier == "write":
        return ALLOW
    if autonomy != "autonomous":
        return APPROVAL
    if tier == "outward" and not granted:
        return APPROVAL
    return ALLOW


def outcome(
    *,
    frame: Mapping[str, Any],
    narrowing: Mapping[str, Any],
    definition: Mapping[str, Any],
    agent_eur: float | None,
    connection: str,
    tool: str,
    right: str,
    tier: str,
    value: float | None,
    attributes: Mapping[str, Any],
    skill_thresholds: Sequence[float | None] = (),
) -> int:
    """The old verdict on one call: the frame's decision, then, on ALLOW, the
    autonomy posture."""
    decided = authorize(
        effective(frame, narrowing),
        connection=connection,
        right=right,
        tool=tool,
        value=value,
        attributes=attributes,
        extra_thresholds=(agent_eur, *skill_thresholds),
    )
    if decided != ALLOW:
        return decided
    return posture(tier, autonomy_of(definition), granted=tier in grants_of(definition))
