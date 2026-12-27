"""The personal tables: a row is its member's alone, and closed while no member is
bound; it goes with the login and the member, and is in no backup."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.backup.tables import EXCLUDED_TABLES, exported_tables
from oc8.db.base import Base
from oc8.db.session import bind_member, tenant_session
from tests.backup.test_restore_service import _kek, acme_tenant, actor  # noqa: F401
from tests.conftest import AppSessionFactory
from tests.world.own.rows import OWN, entry, login, source

pytestmark = pytest.mark.asyncio

_NAMES = ("world_own_source", "world_own_entry", "world_own_person")


async def _member(db: AsyncSession, tenant: uuid.UUID, **fields: Any) -> uuid.UUID:
    row = m.OrgMember(
        tenant_id=tenant, subject=uuid.uuid4().hex, subject_uuid=uuid.uuid4(), **fields
    )
    db.add(row)
    await db.flush()
    return row.id


async def _fill(db: AsyncSession, tenant: uuid.UUID, member: uuid.UUID) -> m.OAuthConnection:
    signed_in = await login(db, tenant, member)
    await entry(db, await source(db, signed_in), "max@kunde.example")
    return signed_in


async def _counts(db: AsyncSession) -> list[int]:
    """By raw SQL, as the app's own role."""
    assert await db.scalar(text("SELECT current_user")) == "oc8_app"
    return [await db.scalar(text(f"SELECT count(*) FROM {name}")) or 0 for name in _NAMES]


async def test_only_the_bound_member_sees_a_row(app_session: AppSessionFactory) -> None:
    tenant, elsewhere = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        anna, admin = await _member(db, tenant), await _member(db, tenant, all_departments=True)
        await _fill(db, tenant, anna)
        assert await _counts(db) == [1, 1, 1]
    async with app_session(tenant) as db:
        assert await _counts(db) == [0, 0, 0]
        for other in (admin, uuid.uuid4()):
            await bind_member(db, other)
            assert await _counts(db) == [0, 0, 0]
            for name in _NAMES:
                gone = await db.execute(text(f"DELETE FROM {name} RETURNING id"))
                assert gone.all() == []
        await bind_member(db, anna)
        assert await _counts(db) == [1, 1, 1]
        await bind_member(db, None)
        assert await _counts(db) == [0, 0, 0]
    async with app_session(elsewhere) as db:
        await bind_member(db, anna)
        assert await _counts(db) == [0, 0, 0]


async def test_the_binding_ends_with_the_transaction() -> None:
    tenant = uuid.uuid4()
    # The pooled session of the app: the next transaction has the same connection.
    async with tenant_session(tenant) as db:
        anna = await _member(db, tenant)
        await _fill(db, tenant, anna)
        await db.commit()
        # As many places do: only the organisation is bound again.
        await db.execute(
            text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant)}
        )
        # The setting is there and empty now, not missing.
        assert await db.scalar(text("SELECT current_setting('app.member_id', true)")) == ""
        assert await _counts(db) == [0, 0, 0]


@pytest.mark.parametrize("bound", ["ben", None])
@pytest.mark.parametrize("table", [model.__table__ for model in OWN], ids=_NAMES)
async def test_nobody_writes_for_another_member(
    app_session: AppSessionFactory, table: Any, bound: str | None
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna, ben = await _member(db, tenant), await _member(db, tenant)
        await _fill(db, tenant, anna)
        row = dict((await db.execute(select(table))).one()._mapping)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with app_session(tenant) as db:
            await bind_member(db, ben if bound else None)
            await db.execute(insert(table).values({**row, "id": uuid.uuid4()}))


@pytest.mark.parametrize("table", ["world_own_entry", "world_own_person"])
async def test_a_row_below_somebody_elses_is_refused_as_below_none(
    app_session: AppSessionFactory, table: str
) -> None:
    """Else one could learn of an id whether it is there."""
    tenant, target = uuid.uuid4(), Base.metadata.tables[table]
    above = "source_id" if table == "world_own_entry" else "entry_id"
    async with app_session(tenant) as db:
        anna, ben = await _member(db, tenant), await _member(db, tenant)
        await _fill(db, tenant, anna)
        row = dict((await db.execute(select(target))).one()._mapping)
    errors = []
    for of in (row[above], uuid.uuid4()):
        with pytest.raises(IntegrityError, match=f"fk_{table}_") as raised:
            async with app_session(tenant) as db:
                await bind_member(db, ben)
                mine = {**row, "id": uuid.uuid4(), "member_id": ben, above: of}
                await db.execute(insert(target).values(mine))
        errors.append(str(raised.value.orig).replace(str(of), "it"))
    assert errors[0] == errors[1]


@pytest.mark.parametrize("gone", ["login", "member"])
async def test_the_rows_go_with_the_login_and_the_member(
    app_session: AppSessionFactory, gone: str
) -> None:
    """By the foreign keys, whoever is bound."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        anna = await _member(db, tenant)
        signed_in = await _fill(db, tenant, anna)
        await bind_member(db, None)
        if gone == "login":
            await db.execute(delete(m.OAuthConnection).where(m.OAuthConnection.id == signed_in.id))
        else:
            await db.execute(delete(m.OrgMember).where(m.OrgMember.id == anna))
        await bind_member(db, anna)
        assert await _counts(db) == [0, 0, 0]


async def test_a_restore_leaves_them_empty_and_does_not_fail(
    app_session: AppSessionFactory,
    acme_tenant: uuid.UUID,  # noqa: F811
    actor: uuid.UUID,  # noqa: F811
) -> None:
    assert set(_NAMES) == {name for name in Base.metadata.tables if name.startswith("world_own")}
    assert set(_NAMES) <= EXCLUDED_TABLES
    assert not exported_tables() & set(_NAMES)
    async with app_session(acme_tenant) as db:
        anna = await _member(db, acme_tenant)
        await _fill(db, acme_tenant, anna)
        # Not even while its member is bound.
        _, archive = await export_archive(db, tenant_id=acme_tenant, passphrase=None)
    async with app_session(acme_tenant) as db:
        await restore_from_archive(
            db,
            tenant_id=acme_tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="human",
            actor_id=actor,
        )
    async with app_session(acme_tenant) as db:
        assert await db.get(m.OrgMember, anna) is not None
        assert await db.scalar(select(func.count()).select_from(m.OAuthConnection)) == 1
        await bind_member(db, anna)
        assert await _counts(db) == [0, 0, 0]


@pytest.mark.parametrize(
    ("table", "values", "constraint"),
    [
        ("world_own_source", {}, "uq_world_own_source_oauth"),
        ("world_own_source", {"oauth_connection_id": None}, "ck_world_own_source_one_login"),
        ("world_own_source", {"feed": "x", "state": "x"}, "ck_world_own_source_state"),
        ("world_own_entry", {}, "uq_world_own_entry_there"),
        ("world_own_entry", {"there": "x", "kind": "x"}, "ck_world_own_entry_kind"),
        ("world_own_entry", {"there": "x", "title": "t" * 501}, "ck_world_own_entry_title"),
        ("world_own_person", {"role": "x"}, "ck_world_own_person_role"),
    ],
)
async def test_what_a_table_refuses(
    app_session: AppSessionFactory, table: str, values: dict[str, Any], constraint: str
) -> None:
    tenant, target = uuid.uuid4(), Base.metadata.tables[table]
    async with app_session(tenant) as db:
        await _fill(db, tenant, await _member(db, tenant))
        row = dict((await db.execute(select(target))).one()._mapping)
        with pytest.raises(IntegrityError, match=constraint):
            async with db.begin_nested():
                await db.execute(insert(target).values({**row, "id": uuid.uuid4(), **values}))
