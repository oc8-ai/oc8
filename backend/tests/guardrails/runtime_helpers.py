"""Test helpers: a `GuardrailContext` for tests written against the old
per-connection policies.

`guardrails_for(policies)` is the agent whose narrowing those policies are,
in a department without a frame, from before rules: `guardrails_of` turns
them into the rules they mean, so B0 decides as the old frame check did --
plus the basic setting (`definition`'s autonomy, `ausgewogen` by default),
which the old B5 posture applied after B0."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from oc8.authz.pdp import ToolPolicy
from oc8.guardrails.runtime import GuardrailContext, context_from


def guardrails_for(
    policies: Mapping[str, ToolPolicy] | None = None,
    *,
    frame: Mapping[str, Any] | None = None,
    definition: Mapping[str, Any] | None = None,
    agent_threshold_eur: float | None = None,
) -> GuardrailContext:
    narrowing = {"tools": {key: p.to_json() for key, p in (policies or {}).items()}}
    return context_from(
        payload={"narrowing": narrowing, "definition": dict(definition or {})},
        frame=frame or {},
        statuses={},
        agent_threshold_eur=agent_threshold_eur,
    )
