"""A payload as it read before migration 0165 took the old guardrail
settings out of it, for a person's confirmation only.

A confirmation's fingerprint (`connections.confirmation`, `connections.
access.binding_fingerprint`) hashes the version's definition and judges
its narrowing's tool policies. 0165 took `autonomy`, `b5_grants` and the
narrowing's guardrail fields out, which would change every fingerprint and
break every confirmation, though nothing was loosened: the rules hold all
of it, and the grant judges them (`guardrails.tightening`). So the
fingerprint reads the row as it was (`legacy_strip.restore` against the
backup 0165 kept in `agent_guardrail_legacy`): a version 0165 changed by
its own backup, any other payload of the agent -- its working copy, a
version published since -- by the agent's. Nothing enforces these values;
an agent without a backup reads as it is.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.guardrails.legacy_strip import restore


async def _backup(
    db: AsyncSession, agent: m.Agent, version_id: uuid.UUID | None
) -> m.AgentGuardrailLegacy | None:
    rows = (
        await db.execute(
            select(m.AgentGuardrailLegacy).where(
                m.AgentGuardrailLegacy.agent_id == agent.id,
                m.AgentGuardrailLegacy.source.in_(("agent", "agent_version")),
            )
        )
    ).scalars()
    by_source: dict[str, m.AgentGuardrailLegacy] = {}
    for row in rows:
        if row.source == "agent_version" and row.row_id == version_id:
            by_source["version"] = row
        elif row.source == "agent":
            by_source["agent"] = row
    return by_source.get("version") or by_source.get("agent")


async def legacy_view(
    db: AsyncSession,
    agent: m.Agent,
    payload: Mapping[str, Any],
    version_id: uuid.UUID | None,
) -> dict[str, Any]:
    """`payload` (of `version_id`, or the working copy for None) with the
    old guardrail settings put back; see the module docstring."""
    out = dict(payload)
    backup = await _backup(db, agent, version_id)
    if backup is None:
        return out
    narrowing, definition = restore(
        out.get("narrowing") if isinstance(out.get("narrowing"), Mapping) else {},
        out.get("definition") if isinstance(out.get("definition"), Mapping) else {},
        {
            "narrowing": backup.narrowing,
            "definition": backup.definition,
            "stripped_narrowing": backup.stripped_narrowing,
        },
    )
    # A null stays null: the strip left it alone.
    if isinstance(out.get("narrowing"), Mapping):
        out["narrowing"] = narrowing
    if isinstance(out.get("definition"), Mapping):
        out["definition"] = definition
    return out
