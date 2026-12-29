"""The systems an administrator blocked for people's own logins.

A blocked system is used through no person's own login: not by Oscar, not by an agent, and
nothing of theirs is read from it. Oscar gets no login of the organisation for it either. An
agent goes on with a login of the organisation. What was read before stays stored and is not
shown while the block lasts.

A system is named by its tool key, as everywhere in `connections`. Read as stored now, before
every use: a block bites on the next call."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m

#: In `organization.settings`: a list of tool keys.
BLOCKED_SYSTEMS_SETTING: Final = "blocked_systems"


async def blocked_systems(db: AsyncSession, tenant_id: uuid.UUID) -> frozenset[str]:
    """The tool keys of the blocked systems."""
    settings = await db.scalar(
        select(m.Organization.settings).where(m.Organization.id == tenant_id)
    )
    return _named(settings)


async def blocked_for_member(db: AsyncSession, member_id: uuid.UUID) -> frozenset[str]:
    """`blocked_systems` of the member's organisation."""
    settings = await db.scalar(
        select(m.Organization.settings)
        .join(m.OrgMember, m.OrgMember.tenant_id == m.Organization.id)
        .where(m.OrgMember.id == member_id)
    )
    return _named(settings)


def _named(settings: Any) -> frozenset[str]:
    listed = settings.get(BLOCKED_SYSTEMS_SETTING) if isinstance(settings, dict) else None
    return frozenset(filter(None, map(str, listed))) if isinstance(listed, list) else frozenset()


async def set_blocked_systems(
    db: AsyncSession, *, tenant_id: uuid.UUID, tool_keys: Collection[str]
) -> None:
    """These and no others. The caller records who did it."""
    organization = await db.get_one(m.Organization, tenant_id)
    kept = sorted({key.strip() for key in tool_keys} - {""})
    organization.settings = {**organization.settings, BLOCKED_SYSTEMS_SETTING: kept}
    await db.flush()


__all__ = [
    "BLOCKED_SYSTEMS_SETTING",
    "blocked_for_member",
    "blocked_systems",
    "set_blocked_systems",
]
