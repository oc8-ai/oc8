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

Migration 0166 typed old template `write`/`send` into `modify` on
department frames and narrowings and lifted the migrated `never` rules
they caused. The fingerprint reads those frames and narrowings as they
were too (`modify_legacy_view`, `department_view`, against
`guardrail_modify_legacy`), wherever the row is still what 0166 wrote. The
rules are not read from here: the grant judges them as the agent runs
(`connections.confirmation._grant_rules`), so a lifted `never` is a
loosening a person confirms again. A personal department's closed frame is
the runtime floor and reads as it is.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz.pdp import frame_is_closed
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
    out = await modify_legacy_view(db, agent, payload, version_id)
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


async def _modify_backups(
    db: AsyncSession, source: str, row_ids: list[uuid.UUID]
) -> dict[uuid.UUID, m.GuardrailModifyLegacy]:
    rows = (
        await db.execute(
            select(m.GuardrailModifyLegacy).where(
                m.GuardrailModifyLegacy.source == source,
                m.GuardrailModifyLegacy.row_id.in_(row_ids),
            )
        )
    ).scalars()
    return {row.row_id: row for row in rows}


def _undone(current: Any, backup: m.GuardrailModifyLegacy | None, key: str) -> Any:
    """`current` as it was before 0166 when 0166 wrote it, else as it is."""
    if backup is None or key not in backup.after or current != backup.after[key]:
        return current
    return backup.before.get(key)


async def modify_legacy_view(
    db: AsyncSession,
    agent: m.Agent,
    payload: Mapping[str, Any],
    version_id: uuid.UUID | None,
) -> dict[str, Any]:
    """`payload` with its narrowing as it read before 0166 typed its
    `write`/`send`: a version's own backup, else the agent's (where the
    payload's narrowing is what 0166 wrote there)."""
    out = dict(payload)
    if "narrowing" not in out:
        return out
    backup = None
    if version_id is not None:
        backup = (await _modify_backups(db, "agent_version", [version_id])).get(version_id)
    if backup is None or "narrowing" not in backup.after:
        backup = (await _modify_backups(db, "agent", [agent.id])).get(agent.id)
    out["narrowing"] = _undone(out["narrowing"], backup, "narrowing")
    return out


async def department_view(
    db: AsyncSession, dept: m.Department | None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The department's `frame` and `frame_capa_defaults` for a person's
    confirmation: as they were before 0166 where they are still what it
    wrote; a closed frame (the runtime floor) as it is."""
    if dept is None:
        return None, None
    backup = (await _modify_backups(db, "department", [dept.id])).get(dept.id)
    frame = dept.frame
    if not frame_is_closed(dict(frame or {})):
        frame = _undone(frame, backup, "frame")
    return frame, _undone(dept.frame_capa_defaults, backup, "frame_capa_defaults")
