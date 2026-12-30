"""After a restore a member who is in the organisation signs in as they did just before it: a
password that was changed because somebody knew it does not work again, and nobody has to
answer with a second factor they no longer have."""

from __future__ import annotations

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
        [row] = await db.scalars(select(m.TotpCredential))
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
        rows = await db.execute(select(m.OrgMember.id, m.OrgMember.subject))
        assert dict(rows.tuples().all()) == {anna.id: ANNA, ben.id: BEN}
        assert (await db.get_one(m.OrgMember, anna.id)).password_hash == "today"


async def test_whoever_was_invited_again_keeps_what_they_chose_then(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    anna, _, archive = await _set_up(app_session, tenant)
    async with app_session(tenant) as db:
        (await db.get_one(m.OrgMember, anna.id)).deleted_at = dt.datetime.now(dt.UTC)
        await db.flush()
        again = _member(tenant, ANNA)
        again.password_hash = "today"
        db.add(again)
        await db.flush()
        db.add(_mail(again, "new"))
    assert await _restore(app_session, tenant, archive) == []
    async with app_session(tenant) as db:
        assert (await db.get_one(m.OrgMember, anna.id)).password_hash == "today"
        [mail] = await db.scalars(
            select(m.SecondFactor.data).where(m.SecondFactor.member_id == anna.id)
        )
        assert mail == {"address": "new"}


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
                .values(deleted_at=dt.datetime.now(dt.UTC), password_hash=None)
            )
    await _restore(target, there, archive)
    async with target(there) as db:
        assert (await db.get_one(m.OrgMember, ben.id)).password_hash == ben.password_hash
        assert (await db.scalars(select(m.SecondFactor.member_id))).all() == [ben.id]
