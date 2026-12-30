"""An agent's narrowing once rules hold its guardrails: assignment only.

A narrowing tool entry says which connections the agent has (`enabled`) and
through which login (`connection_id`, `default_connection_id`). What the
agent may do there lives in its rules (`agent.guardrails`), so every other
field -- `read: false`, `modify: false`, `only`, `approval_eur`,
`approval_actions`, `conditions`, `limits` -- is a guardrail field and no
longer written to a narrowing (`PUT /agents/{id}/narrowing` refuses it with
`guardrails_moved`, the department cascade writes none).

The rights of an assignment entry are on (`read`, `modify`), so the
assignment layer (`runtime.assigned_policies`) does not withhold anything
the rules allow. Under a personal department's closed frame they are the
frame's rights, and its threshold, instead: the frame stays the admin
floor, and a narrowing never reads as claiming more than the frame grants
(`departments.personal.enforce_personal_narrowing`).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from oc8.authz.pdp import ToolPolicy

#: The login fields an assignment entry keeps besides `enabled`.
LOGIN_KEYS: tuple[str, ...] = ("connection_id", "default_connection_id")

#: Every field an assignment entry may carry.
ASSIGNMENT_KEYS: frozenset[str] = frozenset({"enabled", "read", "modify", *LOGIN_KEYS})


def without_logins(tools: Mapping[str, Any]) -> dict[str, Any]:
    """A tools mapping without the logins its entries name (`LOGIN_KEYS`): a
    template or a copy of an agent brings none, whoever gets it chooses."""
    return {
        key: (
            {k: v for k, v in entry.items() if k not in LOGIN_KEYS}
            if isinstance(entry, Mapping)
            else entry
        )
        for key, entry in tools.items()
    }


def _policy(raw: Any) -> ToolPolicy:
    return ToolPolicy.from_json(dict(raw) if isinstance(raw, Mapping) else None)


def assignment_entry(raw: Any, *, frame_policy: Any = None) -> dict[str, Any]:
    """`raw` reduced to an assignment entry: on or off as the stored policy
    reads (a malformed one is off), its login kept. `frame_policy`: the
    closed frame's entry for the key, whose rights the entry takes."""
    entry: dict[str, Any] = {"enabled": _policy(raw).enabled}
    if frame_policy is not None:
        frame = _policy(frame_policy)
        entry["read"], entry["modify"] = frame.read, frame.modify
        if frame.approval_eur is not None:
            # The frame's own, so the entry never reads as dropping it
            # (`pdp.narrowing_within_frame`); the frame holds it anyway.
            entry["approval_eur"] = frame.approval_eur
    else:
        entry["read"], entry["modify"] = True, True
    if isinstance(raw, Mapping):
        for key in LOGIN_KEYS:
            if raw.get(key) is not None:
                entry[key] = copy.deepcopy(raw[key])
    return entry


def guardrail_fields(raw: Any, *, frame_policy: Any = None) -> list[str]:
    """The fields of an enabled tool entry that narrow beyond assignment,
    sorted; empty for an assignment entry or a switched-off one. A right
    the closed frame (`frame_policy`) does not grant may stay off: that is
    the frame's, not the agent's."""
    if not isinstance(raw, Mapping) or not raw.get("enabled"):
        return []
    frame = _policy(frame_policy) if frame_policy is not None else None
    found: list[str] = []
    for right in ("read", "modify"):
        if right in raw and raw[right] is not True:
            if frame is not None and not getattr(frame, right):
                continue
            found.append(right)
    eur = raw.get("approval_eur")
    if eur is not None and not (frame is not None and eur == frame.approval_eur):
        found.append("approval_eur")
    for key in ("approval_actions", "only", "conditions", "limits"):
        if raw.get(key):
            found.append(key)
    return sorted(found)
