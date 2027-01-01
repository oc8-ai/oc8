"""A member removed since the backup comes back with a restore, and its result says who."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from tests.backup.test_restore_service import other_instance  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _member(tenant: uuid.UUID, subject: str, name: str = "") -> m.OrgMember:
    return m.OrgMember(
        tenant_id=tenant, subject=subject, subject_uuid=uuid.uuid4(), display_name=name
    )


async def _set_up(app_session: AppSessionFactory, tenant: uuid.UUID) -> bytes:
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:12]}", name="ACME", region="eu"))
        await db.flush()
        gone = _member(tenant, "old@example.com", "Long Gone")
        gone.deleted_at = dt.datetime.now(dt.UTC)
        db.add_all(
            [
                gone,
                _member(tenant, "anna@example.com", "Anna"),
                _member(tenant, "ben@example.com"),
                _member(tenant, "carla@example.com", "Carla"),
                _member(tenant, "dora@example.com", "Dora"),
            ]
        )
    async with app_session(tenant) as db:
        return (await export_archive(db, tenant_id=tenant, passphrase=None))[1]


async def _restore(app_session: AppSessionFactory, tenant: uuid.UUID, archive: bytes) -> list[str]:
    async with app_session(tenant) as db:
        result = await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
        return result.members_back


async def test_the_result_names_who_is_back(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        for one in await db.scalars(select(m.OrgMember).where(m.OrgMember.deleted_at.is_(None))):
            if one.display_name != "Dora":
                one.deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        # Invited again since: another member, as far as anybody can tell.
        db.add(_member(tenant, "carla@example.com", "Carla"))
    assert await _restore(app_session, tenant, archive) == ["Anna", "ben@example.com", "Carla"]
    async with app_session(tenant) as db:
        here = await db.scalars(select(m.OrgMember.subject).where(m.OrgMember.deleted_at.is_(None)))
        assert {one.split("@")[0] for one in here} == {"anna", "ben", "carla", "dora"}
        event = (
            await db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "restore"))
        ).one()
        assert len(event.resource["members_back"]) == 3


async def test_nobody_when_nobody_was_removed(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    archive = await _set_up(app_session, tenant)
    assert await _restore(app_session, tenant, archive) == []


async def test_nobody_on_a_new_installation(
    app_session: AppSessionFactory,
    other_instance: AppSessionFactory,  # noqa: F811
) -> None:
    tenant, there = uuid.uuid4(), uuid.uuid4()
    archive = await _set_up(app_session, tenant)
    async with other_instance(there) as db:
        db.add(m.Organization(id=there, slug=f"t-{there.hex[:12]}", name="Neu", region="eu"))
        db.add(_member(there, "admin@example.com", "Admin"))
    assert await _restore(other_instance, there, archive) == []
