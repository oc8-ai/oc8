"""Writing the settings of an organisation (`Organization.settings`).

They are one JSON value with a key for each setting. Written back whole from what was read
before, a change takes away what somebody else wrote meanwhile: a system an administrator
has just blocked would be open again, and nobody would be told. So this is the only place
that writes them (`tests/architecture/test_organisation_settings_have_one_writer.py`)."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m


async def locked_organization(db: AsyncSession, tenant_id: uuid.UUID) -> m.Organization | None:
    """The organisation as it is stored now. Until the transaction ends nobody else changes
    it: for whoever decides by a setting what to write.

    Only those who write it wait. Reading goes on, and so does writing rows that belong to
    the organisation. Take it late, and not in a transaction that then waits for something
    outside, such as a model or another system."""
    # What the caller changed on the row already would be read over.
    await db.flush()
    return await db.get(
        m.Organization,
        tenant_id,
        populate_existing=True,
        with_for_update={"key_share": True},
    )


async def change_settings(
    db: AsyncSession,
    tenant_id: uuid.UUID,
    changed: Mapping[str, Any],
    *,
    without: Collection[str] = (),
) -> m.Organization | None:
    """Set these keys and take away those of `without`; every other key stays as it is
    stored now. None: there is no such organisation. Flushes, and leaves the commit and the
    audit entry to the caller."""
    organization = await locked_organization(db, tenant_id)
    if organization is None:
        return None
    kept = {k: v for k, v in (organization.settings or {}).items() if k not in without}
    # Replaced whole, or SQLAlchemy never notices the change.
    organization.settings = {**kept, **changed}
    await db.flush()
    return organization
