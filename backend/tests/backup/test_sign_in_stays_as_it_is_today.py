"""After a restore a member who is in the organisation signs in as they did just before it: a
password that was changed because somebody knew it does not work again, and nobody has to
answer with a second factor they no longer have."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pyotp
import pytest
from httpx import AsyncClient, Response
from sqlalchemy import delete, select, update

from oc8 import models as m
from oc8.auth.password import hash_password
from oc8.authz.scope import subject_uuid_for
from oc8.backup.archive import export_archive
from oc8.backup.service import restore_from_archive
from oc8.secrets.service import store_secret
from tests.auth.test_password_auth import (  # noqa: F401
    app_with_db,
    client,
    db_session,
    org_in_db,
)
from tests.backup.test_restore_service import _kek, other_instance  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_kek")]
PASSPHRASE = "correct horse battery"
OLD, NEW = "Old-Password-1!", "New-Password-2!"
ANNA, BEN = "anna@example.com", "ben@example.com"
OLD_CODES, NEW_CODES = pyotp.random_base32(), pyotp.random_base32()


def _member(tenant: uuid.UUID, address: str, password: str = OLD) -> m.OrgMember:
    return m.OrgMember(
        id=uuid.uuid4(),
        tenant_id=tenant,
        subject=address,
        subject_uuid=subject_uuid_for(address),
        email=address,
        password_hash=hash_password(password),
    )


async def _totp(db: Any, member: m.OrgMember, secret: str) -> None:
    ref = f"totp:{member.id}"
    await store_secret(db, tenant_id=member.tenant_id, name=ref, value=secret, kind="totp")
    db.add(
        m.TotpCredential(
            tenant_id=member.tenant_id,
            member_id=member.id,
            secret_ref=ref,
            enrolled_at=dt.datetime.now(dt.UTC),
            backup_codes=[{"hash": secret, "used_at": None}],
        )
    )


def _mail(member: m.OrgMember, address: str) -> m.SecondFactor:
    return m.SecondFactor(
        tenant_id=member.tenant_id, member_id=member.id, method="email", data={"address": address}
    )


async def _set_up(
    app_session: AppSessionFactory, tenant: uuid.UUID, *, totp: bool = False
) -> tuple[m.OrgMember, m.OrgMember, bytes]:
    async with app_session(tenant) as db:
        if await db.get(m.Organization, tenant) is None:
            db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:12]}", name="A", region="eu"))
            await db.flush()
        anna, ben = _member(tenant, ANNA), _member(tenant, BEN)
        ben.all_departments = True
        db.add_all([anna, ben])
        await db.flush()
        db.add(_mail(ben, "old"))
        if totp:
            await _totp(db, anna, OLD_CODES)
    async with app_session(tenant) as db:
        _, archive = await export_archive(db, tenant_id=tenant, passphrase=PASSPHRASE)
    return anna, ben, archive


async def _restore(app_session: AppSessionFactory, tenant: uuid.UUID, archive: bytes) -> list[str]:
    async with app_session(tenant) as db:
        result = await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=PASSPHRASE,
            actor_type="operator",
            actor_id=None,
        )
        return result.members_back


async def _login(http: AsyncClient, address: str, password: str) -> Response:
    return await http.post("/api/v1/auth/login", json={"email": address, "password": password})


async def test_a_changed_password_and_a_renewed_factor_stay(
    client: AsyncClient,  # noqa: F811
    org_in_db: m.Organization,  # noqa: F811
    app_session: AppSessionFactory,
) -> None:
    tenant = org_in_db.id
    anna, _, archive = await _set_up(app_session, tenant, totp=True)
    signed_out = dt.datetime.now(dt.UTC)
    async with app_session(tenant) as db:
        mine = await db.get_one(m.OrgMember, anna.id)
        mine.password_hash, mine.sessions_revoked_at = hash_password(NEW), signed_out
        await db.execute(delete(m.TotpCredential))
        await db.flush()
        await _totp(db, mine, NEW_CODES)
    await _restore(app_session, tenant, archive)
    assert (await _login(client, ANNA, OLD)).status_code == 401
    asked = (await _login(client, ANNA, NEW)).json()
    assert asked["requiresTotpCode"], asked
    answers = [
        await client.post(
            "/api/v1/auth/totp/verify",
            json={"code": pyotp.TOTP(secret).now()},
            headers={"Authorization": f"Bearer {asked['token']}"},
        )
        for secret in (OLD_CODES, NEW_CODES)
    ]
    assert [one.status_code == 200 for one in answers] == [False, True]
    async with app_session(tenant) as db:
        assert (await db.get_one(m.OrgMember, anna.id)).sessions_revoked_at == signed_out
        mine = m.TotpCredential.member_id == anna.id
        [row] = await db.scalars(select(m.TotpCredential).where(mine))
        assert row.backup_codes[0]["hash"] == NEW_CODES


async def test_a_factor_set_up_since_stays_and_one_taken_away_does_not_return(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        await db.execute(delete(m.SecondFactor))
        await _totp(db, anna, NEW_CODES)
        db.add(_mail(anna, "new"))
    await _restore(app_session, tenant, archive)
    async with app_session(tenant) as db:
        assert (await db.scalars(select(m.TotpCredential.member_id))).all() == [anna.id]
        assert (await db.scalars(select(m.SecondFactor.member_id))).all() == [anna.id]


async def test_whoever_changed_their_address_signs_in_with_the_new_one(
    app_session: AppSessionFactory,
) -> None:
    """Else the session of whoever restores would name nobody."""
    tenant = uuid.uuid4()
    anna, _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        mine = await db.get_one(m.OrgMember, anna.id)
        mine.subject = mine.email = "anna@new.example"
        mine.subject_uuid = subject_uuid_for("anna@new.example")
    assert await _restore(app_session, tenant, archive) == []
    async with app_session(tenant) as db:
        mine = await db.get_one(m.OrgMember, anna.id)
        assert (mine.subject, mine.email) == ("anna@new.example",) * 2
        assert mine.subject_uuid == subject_uuid_for("anna@new.example")


async def test_an_address_that_belongs_to_somebody_who_comes_back_is_theirs(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, ben, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, ben.id)).deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        mine = await db.get_one(m.OrgMember, anna.id)
        mine.subject, mine.subject_uuid = BEN, subject_uuid_for(BEN)
        mine.password_hash = "today"
    assert await _restore(app_session, tenant, archive) == [BEN]
    async with app_session(tenant) as db:
        live = m.OrgMember.deleted_at.is_(None)
        rows = await db.execute(select(m.OrgMember.id, m.OrgMember.subject).where(live))
        assert dict(rows.tuples().all()) == {anna.id: ANNA, ben.id: BEN}
        assert (await db.get_one(m.OrgMember, anna.id)).password_hash == "today"


async def test_whoever_took_the_address_of_a_removed_administrator_does_not_become_them(
    client: AsyncClient,  # noqa: F811
    org_in_db: m.Organization,  # noqa: F811
    app_session: AppSessionFactory,
) -> None:
    tenant = org_in_db.id
    ben, anna, _ = await _set_up(app_session, tenant, totp=True)
    boss, plain = ben.id, anna.id
    async with app_session(tenant) as db:
        admin = await db.scalar(select(m.Role).where(m.Role.name == "org_admin"))
        if admin is None:
            db.add(admin := m.Role(tenant_id=tenant, name="org_admin"))
        db.add(plainly := m.Role(tenant_id=tenant, name=f"plain-{uuid.uuid4().hex[:8]}"))
        await db.flush()
        admin_role, plain_role = admin.id, plainly.id
        (await db.get_one(m.OrgMember, boss)).role_id = admin_role
        (await db.get_one(m.OrgMember, plain)).role_id = plain_role
        await db.execute(delete(m.SecondFactor))
    async with app_session(tenant) as db:
        _, archive = await export_archive(db, tenant_id=tenant, passphrase=PASSPHRASE)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, boss)).deleted_at = dt.datetime.now(dt.UTC)
        await db.execute(delete(m.TotpCredential))
        await db.flush()
        taker = await db.get_one(m.OrgMember, plain)
        taker.subject = taker.email = ANNA
        taker.subject_uuid = subject_uuid_for(ANNA)
        taker.password_hash = hash_password(NEW)
        await _totp(db, taker, NEW_CODES)
    assert await _restore(app_session, tenant, archive) == [ANNA]

    # A sign-in counts from the second after the restore.
    await asyncio.sleep(1.1)
    assert (await _login(client, ANNA, NEW)).status_code == 401
    for address, password, theirs, other in (
        (ANNA, OLD, OLD_CODES, NEW_CODES),
        (BEN, NEW, NEW_CODES, OLD_CODES),
    ):
        asked = (await _login(client, address, password)).json()
        assert asked["requiresTotpCode"], asked
        answers = [
            await client.post(
                "/api/v1/auth/totp/verify",
                json={"code": pyotp.TOTP(secret).now()},
                headers={"Authorization": f"Bearer {asked['token']}"},
            )
            for secret in (other, theirs)
        ]
        assert [one.status_code == 200 for one in answers] == [False, True]
    async with app_session(tenant) as db:
        live = m.OrgMember.deleted_at.is_(None)
        rows = await db.execute(select(m.OrgMember.subject, m.OrgMember.role_id).where(live))
        assert dict(rows.tuples().all()) == {ANNA: admin_role, BEN: plain_role}


async def test_no_session_opens_the_account_whose_address_it_names_by_now(
    app_session: AppSessionFactory,
) -> None:
    """A session names its member by the address, and the restore moves three of them on."""
    tenant = uuid.uuid4()
    anna, ben, _ = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        db.add(carla := _member(tenant, "carla@example.com"))
    async with app_session(tenant) as db:
        _, archive = await export_archive(db, tenant_id=tenant, passphrase=PASSPHRASE)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, ben.id)).deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        for one, address in ((anna, BEN), (carla, ANNA)):
            row = await db.get_one(m.OrgMember, one.id)
            row.subject, row.subject_uuid = address, subject_uuid_for(address)
            await db.flush()
    before = dt.datetime.now(dt.UTC)
    await _restore(app_session, tenant, archive)
    async with app_session(tenant) as db:
        live = m.OrgMember.deleted_at.is_(None)
        rows = (await db.scalars(select(m.OrgMember).where(live))).all()
        assert {row.id: row.subject for row in rows} == {
            one.id: one.subject for one in (anna, ben, carla)
        }
        assert all(row.sessions_revoked_at and row.sessions_revoked_at >= before for row in rows)


async def test_whoever_was_invited_again_comes_back_as_at_the_backup(
    app_session: AppSessionFactory,
) -> None:
    """The same address does not prove the same person."""
    tenant = uuid.uuid4()
    anna, _, archive = await _set_up(app_session, tenant, totp=True)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, anna.id)).deleted_at = dt.datetime.now(dt.UTC)
        await db.execute(delete(m.TotpCredential))
        await db.flush()
        again = _member(tenant, ANNA, NEW)
        again.all_departments = True
        db.add(again)
        await db.flush()
        await _totp(db, again, NEW_CODES)
        db.add(_mail(again, "new"))
    before = dt.datetime.now(dt.UTC)
    assert await _restore(app_session, tenant, archive) == [ANNA]
    async with app_session(tenant) as db:
        mine = await db.get_one(m.OrgMember, anna.id)
        assert (mine.password_hash, mine.all_departments) == (anna.password_hash, False)
        assert mine.sessions_revoked_at is not None and mine.sessions_revoked_at >= before
        [factor] = await db.scalars(select(m.TotpCredential))
        assert (factor.member_id, factor.backup_codes[0]["hash"]) == (anna.id, OLD_CODES)
        assert (await db.scalars(select(m.SecondFactor.data))).all() == [{"address": "old"}]
        names = await db.scalars(select(m.Secret.name).where(m.Secret.name.like("totp:%")))
        assert names.all() == [f"totp:{anna.id}"]


@pytest.mark.parametrize("new_installation", [False, True])
async def test_whoever_comes_back_signs_in_as_at_the_backup(
    app_session: AppSessionFactory,
    other_instance: AppSessionFactory,  # noqa: F811
    new_installation: bool,
) -> None:
    tenant = uuid.uuid4()
    _, ben, archive = await _set_up(app_session, tenant)
    target, there = (other_instance, uuid.uuid4()) if new_installation else (app_session, tenant)
    async with target(there) as db:
        if new_installation:
            db.add(m.Organization(id=there, slug=f"t-{there.hex[:12]}", name="Neu", region="eu"))
            await db.flush()
            # Whoever set it up has the address of somebody in the backup.
            db.add(_member(there, BEN, NEW))
        else:
            await db.execute(delete(m.SecondFactor))
            await db.execute(
                update(m.OrgMember)
                .where(m.OrgMember.id == ben.id)
                .values(
                    deleted_at=dt.datetime.now(dt.UTC), password_hash=None, all_departments=False
                )
            )
    await _restore(target, there, archive)
    async with target(there) as db:
        his = await db.get_one(m.OrgMember, ben.id)
        assert (his.password_hash, his.all_departments) == (ben.password_hash, True)
        # Of a new installation nobody has a session yet.
        assert (his.sessions_revoked_at is None) == new_installation
        assert (await db.scalars(select(m.SecondFactor.member_id))).all() == [ben.id]
