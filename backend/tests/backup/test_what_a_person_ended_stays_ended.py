"""A restore does not link a lost phone again, nor connect an account its member disconnected
since the backup. On a new installation, where nobody is there yet, both come along."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.backup.archive import export_archive
from oc8.backup.service import RestorePreview, preview_restore, restore_from_archive
from oc8.secrets.service import SecretNotFound, resolve_secret, store_secret
from tests.backup.test_restore_service import _kek, other_instance  # noqa: F401
from tests.conftest import AppSessionFactory

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("_kek")]
PASSPHRASE = "correct horse battery"


class Company:
    """Anna and Ben, each with a linked phone and own logins, and one login of the company."""

    def __init__(self, tenant: uuid.UUID) -> None:
        self.tenant = tenant
        self.anna, self.ben = uuid.uuid4(), uuid.uuid4()
        self.links = {self.anna: uuid.uuid4(), self.ben: uuid.uuid4()}
        self.logins = {self.anna: uuid.uuid4(), self.ben: uuid.uuid4(), None: uuid.uuid4()}
        self.accounts = {self.anna: uuid.uuid4(), self.ben: uuid.uuid4()}

    def ref(self, member: uuid.UUID | None) -> str:
        return f"credential/{self.logins[member]}/token"


@pytest.fixture
def company() -> Iterator[Company]:
    yield Company(uuid.uuid4())


async def _set_up(app_session: AppSessionFactory, one: Company) -> bytes:
    tenant = one.tenant
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:12]}", name="ACME", region="eu"))
        await db.flush()
        for name, member in (("anna", one.anna), ("ben", one.ben)):
            subject = f"{name}-{tenant}"
            db.add(
                m.OrgMember(
                    id=member,
                    tenant_id=tenant,
                    subject=subject,
                    subject_uuid=uuid.uuid4(),
                )
            )
            await db.flush()
            db.add(_link(one, member, f"chat-{name}", one.links[member]))
            db.add(
                m.OAuthConnection(
                    id=one.accounts[member],
                    tenant_id=tenant,
                    provider="google",
                    account_label=name,
                    access_secret_ref=f"oauth/{one.accounts[member]}/access",
                    client_source="tenant",
                    owner_member_id=member,
                )
            )
        for owner in one.logins:
            await store_secret(db, tenant_id=tenant, name=one.ref(owner), value="pw")
            db.add(
                m.Credential(
                    id=one.logins[owner],
                    tenant_id=tenant,
                    name="Shop",
                    credential_type="shop",
                    secret_refs={"token": one.ref(owner)},
                    owner_member_id=owner,
                )
            )
    async with app_session(tenant) as db:
        return (await export_archive(db, tenant_id=tenant, passphrase=PASSPHRASE))[1]


def _link(
    one: Company, member: uuid.UUID, account: str, link: uuid.UUID | None = None
) -> m.ApprovalChannelBinding:
    return m.ApprovalChannelBinding(
        id=link or uuid.uuid4(),
        tenant_id=one.tenant,
        channel="telegram",
        user_id=uuid.uuid4(),
        member_id=member,
        external_id=account,
    )


async def _anna_ends_hers(app_session: AppSessionFactory, one: Company) -> None:
    async with app_session(one.tenant) as db:
        for model, row in (
            (m.ApprovalChannelBinding, one.links[one.anna]),
            (m.Credential, one.logins[one.anna]),
            (m.OAuthConnection, one.accounts[one.anna]),
        ):
            await db.execute(delete(model).where(model.id == row))
        await db.execute(delete(m.Secret).where(m.Secret.name == one.ref(one.anna)))


async def _restore(
    app_session: AppSessionFactory, tenant: uuid.UUID, archive: bytes
) -> tuple[RestorePreview, tuple[int, int]]:
    async with app_session(tenant) as db:
        told = await preview_restore(db, tenant_id=tenant, archive_bytes=archive)
    async with app_session(tenant) as db:
        result = await restore_from_archive(
            db,
            tenant_id=tenant,
            archive_bytes=archive,
            passphrase=PASSPHRASE,
            actor_type="operator",
            actor_id=None,
        )
    return told, (result.links_left_out, result.logins_left_out)


async def _there(app_session: AppSessionFactory, tenant: uuid.UUID) -> set[uuid.UUID]:
    async with app_session(tenant) as db:
        found = set(
            await db.scalars(
                select(m.ApprovalChannelBinding.id).where(
                    m.ApprovalChannelBinding.revoked_at.is_(None)
                )
            )
        )
        found |= set(await db.scalars(select(m.Credential.id)))
        return found | set(await db.scalars(select(m.OAuthConnection.id)))


def _all(one: Company) -> set[uuid.UUID]:
    return {*one.links.values(), *one.logins.values(), *one.accounts.values()}


async def test_what_anna_ended_stays_ended(
    app_session: AppSessionFactory, company: Company
) -> None:
    archive = await _set_up(app_session, company)
    await _anna_ends_hers(app_session, company)
    told, left_out = await _restore(app_session, company.tenant, archive)
    assert left_out == (1, 2)
    assert (told.links_left_out, told.logins_left_out) == left_out
    anna = company.anna
    hers = {company.links[anna], company.logins[anna], company.accounts[anna]}
    assert await _there(app_session, company.tenant) == _all(company) - hers
    async with app_session(company.tenant) as db:
        with pytest.raises(SecretNotFound):
            await resolve_secret(db, tenant_id=company.tenant, ref=company.ref(anna))
        assert await resolve_secret(db, tenant_id=company.tenant, ref=company.ref(company.ben))


async def test_an_unlinked_phone_is_not_linked_again(
    app_session: AppSessionFactory, company: Company
) -> None:
    """Ending a link keeps its row."""
    archive = await _set_up(app_session, company)
    async with app_session(company.tenant) as db:
        link = await db.get_one(m.ApprovalChannelBinding, company.links[company.anna])
        link.revoked_at = link.created_at
    _, left_out = await _restore(app_session, company.tenant, archive)
    assert left_out == (1, 0)
    assert company.links[company.anna] not in await _there(app_session, company.tenant)


async def test_nothing_is_left_out_when_nothing_was_ended(
    app_session: AppSessionFactory, company: Company
) -> None:
    archive = await _set_up(app_session, company)
    told, left_out = await _restore(app_session, company.tenant, archive)
    assert left_out == (told.links_left_out, told.logins_left_out) == (0, 0)
    assert await _there(app_session, company.tenant) == _all(company)


async def test_a_link_somebody_else_has_today_stays_with_them(
    app_session: AppSessionFactory, company: Company
) -> None:
    archive = await _set_up(app_session, company)
    async with app_session(company.tenant) as db:
        for link in company.links.values():
            await db.execute(
                delete(m.ApprovalChannelBinding).where(m.ApprovalChannelBinding.id == link)
            )
        db.add(_link(company, company.ben, "chat-anna"))
    _, left_out = await _restore(app_session, company.tenant, archive)
    assert left_out == (2, 0)
    async with app_session(company.tenant) as db:
        [kept] = await db.scalars(select(m.ApprovalChannelBinding))
        assert (kept.external_id, kept.member_id) == ("chat-anna", company.ben)


async def test_an_account_connected_again_keeps_the_login_of_today(
    app_session: AppSessionFactory, company: Company
) -> None:
    archive = await _set_up(app_session, company)
    await _anna_ends_hers(app_session, company)
    tenant, anna = company.tenant, company.anna
    entered, account, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    refs = {one: f"credential/{one}/token" for one in (entered, other)}
    token = f"oauth/{account}/access"
    async with app_session(tenant) as db:
        for ref in (*refs.values(), token):
            await store_secret(db, tenant_id=tenant, name=ref, value="new")
        for one, name in ((entered, "Shop"), (other, "Lager")):
            db.add(
                m.Credential(
                    id=one,
                    tenant_id=tenant,
                    name=name,
                    credential_type="shop",
                    secret_refs={"token": refs[one]},
                    owner_member_id=anna,
                )
            )
        db.add(
            m.OAuthConnection(
                id=account,
                tenant_id=tenant,
                provider="google",
                account_label="anna",
                access_secret_ref=token,
                client_source="tenant",
                owner_member_id=anna,
            )
        )
    told, left_out = await _restore(app_session, tenant, archive)
    assert left_out == (told.links_left_out, told.logins_left_out) == (1, 0)
    hers = {company.links[anna], company.logins[anna], company.accounts[anna]}
    there = await _there(app_session, tenant)
    assert there == (_all(company) - hers) | {entered, account}
    async with app_session(tenant) as db:
        for ref in (refs[entered], token):
            assert await resolve_secret(db, tenant_id=tenant, ref=ref) == "new"
        # One that came after the backup goes with the restore, and its secret with it.
        for ref in (refs[other], company.ref(anna)):
            with pytest.raises(SecretNotFound):
                await resolve_secret(db, tenant_id=tenant, ref=ref)


async def test_all_of_it_comes_along_to_a_new_installation(
    app_session: AppSessionFactory,
    other_instance: AppSessionFactory,  # noqa: F811
    company: Company,
) -> None:
    archive = await _set_up(app_session, company)
    await _anna_ends_hers(app_session, company)
    there = uuid.uuid4()
    async with other_instance(there) as db:
        db.add(m.Organization(id=there, slug=f"t-{there.hex[:12]}", name="Neu", region="eu"))
    _, left_out = await _restore(other_instance, there, archive)
    assert left_out == (0, 0)
    assert await _there(other_instance, there) == _all(company)
