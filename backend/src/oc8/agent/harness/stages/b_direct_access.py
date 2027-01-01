"""B0 for the Copilot's direct access (copilot direct access design §6).

Pure, like `b_authorize`. The runtime loads a `DirectAccessView` from the
database before EVERY call, so a revoked grant, a lost seat or a disconnected
system bites on the next call, not the next run.

A call through a grant is decided against the DEPARTMENTS the person sits in
whose frame enables the connection -- never against the Copilot's own
department. It passes when at least one of them grants the call's right. If
any of those that grant it hold the call for a human (`approval_eur`,
`approval_actions`, `conditions`), the call is held: a policy can only add a
gate (§1).

A call through the person's OWN login asks no department for leave: it is theirs. The
departments of theirs that lend the system still add their gates to it -- limits, conditions,
approvers -- and what an administrator set for Oscar himself holds as ever.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal

from oc8.authz.pdp import (
    NOT_THIS_CONNECTION,
    Decision,
    Effect,
    ToolPolicy,
    authorize_tool_call,
    effective_tool_policies,
    frame_denial,
    merge_limits,
    required_right,
)

#: The Copilot's offer tool. Named here so the PEP can decide it without
#: importing the tool registry.
OFFER_DIRECT_ACCESS_TOOL: Final = "offer_direct_access"

#: `Decision.context` key: the department whose own policy holds a direct call.
#: Its approvers decide that call AFTER the person approved it -- a policy only
#: adds a gate, it never replaces the person's (§1).
HOLDING_DEPARTMENT: Final = "holding_department_id"


#: A web chat, a chat in a messenger, or a follow-up nobody is there for.
Door = Literal["web", "messenger", "followup"]


@dataclass(frozen=True)
class DirectAccessView:
    """What this Copilot run may reach right now, for the person it acts for."""

    #: The member the run acts for; None when it acts for nobody.
    member_id: uuid.UUID | None = None
    #: tool key -> (department id, that department's frame policy for the key),
    #: only for keys with an active grant in this conversation that the member
    #: may still use. Ordered by department name.
    granted: Mapping[str, tuple[tuple[uuid.UUID, ToolPolicy], ...]] = field(default_factory=dict)
    #: The keys of `granted` whose grant has ended by itself: only the one call a person
    #: approved may still go there, and it must use that approval up.
    ended: frozenset[str] = frozenset()
    #: The keys of `granted` where each call is the person's to allow: words from a messenger
    #: went into the run, and an access given on the web lets nothing through for them.
    asks: frozenset[str] = frozenset()
    #: tool key -> what the person's own login may be used for in this run. No department
    #: and no grant is asked, and no login of the organisation is ever reached by it.
    own: Mapping[str, ToolPolicy] = field(default_factory=dict)
    #: For keys of `own`: the person's departments that lend the system too, as in `granted`.
    #: They only add their gates.
    lending: Mapping[str, tuple[tuple[uuid.UUID, ToolPolicy], ...]] = field(default_factory=dict)
    #: The door whose rules hold (`connections.causal.rights_door`).
    door: Door = "web"

    @property
    def present_member(self) -> bool:
        """Whether the person is there to be offered an access: in the web chat alone."""
        return self.member_id is not None and self.door == "web"

    def reaches(self, key: str | None) -> bool:
        """Whether the run has either way to the system."""
        return key in self.reached

    @property
    def reached(self) -> frozenset[str]:
        return frozenset({*self.own, *self.granted})

    def gates(self, key: str) -> tuple[tuple[uuid.UUID | None, ToolPolicy], ...]:
        """Whose policies decide a call to the system. The person's own login first: with it
        a department's yes to the call is not needed, so its policy is taken without what it
        withholds."""
        own = self.own.get(key)
        if own is None:
            return self.granted.get(key, ())
        added = (
            (department, replace(policy, read=own.read, modify=own.modify, only=None))
            for department, policy in self.lending.get(key, ())
        )
        return ((None, own), *added)


NO_DIRECT_ACCESS: Final = DirectAccessView()


def _narrowed(
    policy: ToolPolicy, connection_key: str, narrowing: Mapping[str, Any] | None
) -> ToolPolicy:
    """The department's policy intersected with the Copilot's own pinned
    narrowing, by the one intersection every agent's frame goes through. A
    narrowing-only key never grants: only the department frames do."""
    if not narrowing:
        return policy
    frame = {"tools": {connection_key: policy.to_json()}}
    return effective_tool_policies(frame, dict(narrowing))[connection_key]


def offers_direct(
    view: DirectAccessView,
    *,
    connection_key: str,
    tool: str | None,
    scopes: Mapping[str, Any] | None,
    narrowing: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a granted connection's tool may be offered at all -- the same
    rule `direct_access_decision` applies, without the per-call value.

    `tool=None` asks about the connection instead: may anything be READ
    through it. The right is "read"; a department's or the Copilot's `only`
    list does not refuse it unless it leaves no read tool (none of the
    `scopes`' read tools, or -- with no scopes to compare -- nothing at all)."""
    right = "read" if tool is None else required_right(tool, scopes)
    read_tools = _read_tools(scopes)
    return view.member_id is not None and any(
        frame_denial(
            {connection_key: policy},
            connection_key=connection_key,
            right=right,
            tool=tool,
        )
        is None
        and (tool is not None or _leaves_a_read(policy, read_tools))
        for _department, raw in view.gates(connection_key)
        for policy in (_narrowed(raw, connection_key, narrowing),)
    )


def _read_tools(scopes: Mapping[str, Any] | None) -> frozenset[str] | None:
    names = scopes.get("read") if scopes else None
    return frozenset(str(n) for n in names) if isinstance(names, (list, tuple)) else None


def _leaves_a_read(policy: ToolPolicy, read_tools: frozenset[str] | None) -> bool:
    if policy.only is None:
        return True
    return bool(policy.only & read_tools) if read_tools is not None else bool(policy.only)


def direct_limits(
    view: DirectAccessView,
    *,
    connection_key: str,
    narrowing: Mapping[str, Any] | None = None,
) -> ToolPolicy | None:
    """The usage limits that count a call through a grant: every limit any of
    the departments behind the grant sets (narrowed by the Copilot's own),
    counted against the Copilot. A policy only adds a gate, so all of them
    apply; None when none sets one."""
    limits = merge_limits(
        *(
            _narrowed(raw, connection_key, narrowing).limits
            for _department, raw in view.gates(connection_key)
        )
    )
    return ToolPolicy(enabled=True, limits=limits) if limits else None


_RANK = {Effect.ALLOW: 0, Effect.REQUIRE_APPROVAL: 1, Effect.DENY: 2}


#: `Decision.reason_code` of a call that asks only for `DirectAccessView.asks`.
MESSENGER_WORDS: Final = "messenger_words"


def direct_access_decision(
    view: DirectAccessView,
    *,
    connection_key: str | None,
    tool: str,
    scopes: Mapping[str, Any] | None,
    value: float | None,
    attributes: Mapping[str, Any],
    extra_thresholds: Sequence[float | None] = (),
    narrowing: Mapping[str, Any] | None = None,
) -> Decision:
    """A department that does not grant the call is skipped; among those that
    do, the strictest verdict wins (DENY > REQUIRE_APPROVAL > ALLOW), so a
    policy only ever adds a gate (§1)."""
    right = required_right(tool, scopes)
    terms = {"connection": connection_key, "tool": tool, "right": right}
    departments = view.gates(connection_key) if connection_key else ()
    if connection_key is None or view.member_id is None or not departments:
        offer = " -- offer it with offer_direct_access first" if view.door == "web" else ""
        return Decision(
            Effect.DENY,
            f"no direct access to {connection_key!r} in this conversation{offer}",
            reason_code=NOT_THIS_CONNECTION,
            context=terms,
        )
    #: (department id, its own verdict, the verdict with the extra thresholds)
    granting: list[tuple[uuid.UUID | None, Decision, Decision]] = []
    for department_id, raw in departments:
        policy = _narrowed(raw, connection_key, narrowing)
        policies = {connection_key: policy}
        if (
            frame_denial(policies, connection_key=connection_key, right=right, tool=tool)
            is not None
        ):
            continue
        common: dict[str, Any] = {
            "policies": policies,
            "connection_key": connection_key,
            "right": right,
            "tool": tool,
            "value": value,
            "attributes": attributes,
        }
        # Attribution: only the department's RAW policy may name it as the
        # holder, never a hold the Copilot's narrowing or a threshold caused.
        own = authorize_tool_call(**{**common, "policies": {connection_key: raw}})
        full = authorize_tool_call(**common, extra_thresholds=extra_thresholds)
        granting.append((department_id, own, full))
    if not granting:
        return Decision(
            Effect.DENY,
            f"the person you act for may not {right} through {connection_key!r}",
            reason_code=NOT_THIS_CONNECTION,
            context=terms,
        )
    strictest = max(_RANK[full.effect] for _d, _o, full in granting)
    tied = [(d, o, f) for d, o, f in granting if _RANK[f.effect] == strictest]
    if strictest == _RANK[Effect.ALLOW]:
        if connection_key in view.asks:
            return Decision(
                Effect.REQUIRE_APPROVAL,
                "something written in a messenger went into this answer, so each use of this "
                "access is asked about",
                reason_code=MESSENGER_WORDS,
                context=terms,
            )
        return Decision(Effect.ALLOW)
    if strictest == _RANK[Effect.DENY]:
        return tied[0][2]
    # Held: name a department only when its OWN policy produced the hold; a hold
    # that only the Copilot's / a skill's threshold caused is the person's.
    for department_id, own, full in tied:
        if department_id is not None and own.effect is Effect.REQUIRE_APPROVAL:
            return Decision(
                Effect.REQUIRE_APPROVAL,
                full.reason,
                reason_code=full.reason_code,
                context={**full.context, HOLDING_DEPARTMENT: str(department_id)},
            )
    return tied[0][2]
