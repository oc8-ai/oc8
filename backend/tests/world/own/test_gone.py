"""What was read of a member's own goes with its reason, and nothing else does."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from sqlalchemy import func, select, text

from oc8 import models as m
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.copilot.profile import offboard_member
from oc8.credentials.service import update_credential
from oc8.db.session import bind_member
from oc8.world.own.store import OwnChange, Participant, put
from oc8.world.retention import prune
from oc8.world.sources import login_edited, login_removed
from tests.world.own.rows import NOW, OWN, entry, login, source
from tests.world.source import Bridge, Company

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bridge", "redis_url")]

MAX = "max@kunde.example"


async def _left(acme: Company, member: uuid.UUID) -> list[int]:
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, member)
        return [await db.scalar(select(func.count()).select_from(one)) or 0 for one in OWN]


async def _signed_in(
    acme: Company, member: uuid.UUID, account: str = ""
) -> tuple[uuid.UUID, uuid.UUID]:
    """A login of theirs with a live feed and an entry."""
    async with acme.app_session(acme.tenant) as db:
        signed_in = await login(db, acme.tenant, member, account)
        of = await source(db, signed_in, token={"at": 1}, next_at=NOW, claimed_until=NOW)
        await entry(db, of, MAX)
        return signed_in.id, of.id


async def test_a_removed_login_takes_its_own_with_it(acme: Company) -> None:
    anna, ben = await acme.person("anna"), await acme.person("ben")
    first, _ = await _signed_in(acme, anna)
    await _signed_in(acme, anna, "second@acme.test")
    await _signed_in(acme, ben)
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.OAuthConnection, first)
        # Not left to the foreign key.
        await login_removed(db, row)
        await bind_member(db, anna)
        assert await db.scalar(select(func.count()).select_from(m.WorldOwnEntry)) == 1
        await revoke_oauth_connection(db, row)
    assert (await _left(acme, anna), await _left(acme, ben)) == ([1, 1, 1], [1, 1, 1])


async def test_a_removed_mailbox_does_too(acme: Company) -> None:
    anna = await acme.person("anna")
    mailbox = await acme.credential(owner=anna)
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.Credential, mailbox)
        await entry(db, await source(db, row), MAX)
    assert await _left(acme, anna) == [1, 1, 1]
    async with acme.app_session(acme.tenant) as db:
        await delete_credential_with_secrets(db, await db.get_one(m.Credential, mailbox))
    assert await _left(acme, anna) == [0, 0, 0]


async def test_another_account_behind_the_login_empties_it(acme: Company) -> None:
    anna = await acme.person("anna")
    signed_in, of = await _signed_in(acme, anna)
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.OAuthConnection, signed_in)
        # The same one signs in again.
        await login_edited(db, row)
    assert await _left(acme, anna) == [1, 1, 1]
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.OAuthConnection, signed_in)
        row.account_label = "eva@acme.test"
        await login_edited(db, row)
    assert await _left(acme, anna) == [1, 0, 0]
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, anna)
        found = await db.get_one(m.WorldOwnSource, of)
        assert (found.account, found.state) == ("eva@acme.test", "filling")
        assert (found.token, found.next_at, found.claimed_until) == (None, None, None)


@pytest.mark.parametrize("state", ["off", "offered"])
async def test_another_account_switches_nothing_on(acme: Company, state: str) -> None:
    anna = await acme.person("anna")
    async with acme.app_session(acme.tenant) as db:
        signed_in = await login(db, acme.tenant, anna)
        of = await source(db, signed_in, state=state)
        signed_in.account_label = "eva@acme.test"
        await login_edited(db, signed_in)
        await bind_member(db, anna)
        await db.refresh(of)
        assert (of.account, of.state) == ("eva@acme.test", state)


async def test_a_mailbox_at_another_server_is_another_account(
    acme: Company, bridge: Bridge
) -> None:
    """Though its user has the same name there."""
    anna = await acme.person("anna")
    mailbox = await acme.credential(owner=anna)
    async with acme.app_session(acme.tenant) as db:
        row = await db.get_one(m.Credential, mailbox)
        await entry(db, await source(db, row, account="reader"), MAX)
    for values, left in (({"password": "new"}, 1), ({"url": "https://other.acme.test"}, 0)):
        async with acme.app_session(acme.tenant) as db:
            await update_credential(
                db, tenant_id=acme.tenant, credential_id=mailbox, field_values=values
            )
        assert await _left(acme, anna) == [1, left, left]


async def test_a_pass_for_the_old_account_stores_nothing_more(acme: Company) -> None:
    anna = await acme.person("anna")
    signed_in, of = await _signed_in(acme, anna)
    new = OwnChange(there="n", kind="mail", title="New", starts_at=NOW)
    async with acme.app_session(acme.tenant) as passing:
        await bind_member(passing, anna)
        as_read = await passing.get_one(m.WorldOwnSource, of)
        assert await put(passing, as_read, [new])
        await passing.commit()
        async with acme.app_session(acme.tenant) as db:
            row = await db.get_one(m.OAuthConnection, signed_in)
            row.account_label = "eva@acme.test"
            await login_edited(db, row)
        await passing.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(acme.tenant)}
        )
        assert not await put(passing, as_read, [new])
    assert await _left(acme, anna) == [1, 0, 0]


async def test_a_member_who_leaves_takes_theirs_with_them(acme: Company) -> None:
    anna, ben = await acme.person("anna"), await acme.person("ben")
    for who, account in ((anna, ""), (anna, "second@acme.test"), (ben, "")):
        await _signed_in(acme, who, account)
    async with acme.app_session(acme.tenant) as db:
        await offboard_member(db, tenant_id=acme.tenant, member_id=anna)
    assert (await _left(acme, anna), await _left(acme, ben)) == ([0, 0, 0], [1, 1, 1])


async def test_what_the_window_left_behind_is_pruned(acme: Company) -> None:
    """A mail by its time, an appointment by its end; also of who left."""
    anna, ben = await acme.person("anna"), await acme.person("ben")
    day = dt.timedelta(days=1)
    async with acme.app_session(acme.tenant) as db:
        for who in (anna, ben):
            of = await source(db, await login(db, acme.tenant, who))
            for title, kind, starts, ends in (
                ("old mail", "mail", -91 * day, None),
                ("mail", "mail", -89 * day, None),
                ("over", "appointment", -92 * day, -91 * day),
                ("long", "appointment", -120 * day, -89 * day),
                ("ahead", "appointment", 170 * day, 171 * day),
            ):
                ends_at = NOW + ends if ends is not None else None
                await entry(
                    db, of, MAX, title=title, kind=kind, starts_at=NOW + starts, ends_at=ends_at
                )
    await acme.change(m.OrgMember, ben, deleted_at=NOW)
    async with acme.app_session(acme.tenant) as db:
        assert await prune(db, tenant_id=acme.tenant, now=NOW) == 4
    for who in (anna, ben):
        assert await _left(acme, who) == [1, 3, 3]
        async with acme.app_session(acme.tenant) as db:
            await bind_member(db, who)
            titles = set(await db.scalars(select(m.WorldOwnEntry.title)))
            assert titles == {"mail", "long", "ahead"}


async def test_an_entry_is_stored_as_it_is_now(acme: Company) -> None:
    anna = await acme.person("anna")
    people = [
        Participant("MAX@Kunde.de", "Max", "from"),
        Participant("eva@gmail.com", None, "to"),
        Participant("/o=exchange/cn=x", "Old", "to"),
    ]
    first = OwnChange("1", "mail", "a\0" + "x" * 600, NOW, people=people, url="https://x" * 400)
    moved = dt.timedelta(days=200)
    async with acme.app_session(acme.tenant) as db:
        of = await source(db, await login(db, acme.tenant, anna))
        assert await put(db, of, [first, OwnChange("2", "appointment", "Fair", NOW)])
        stored = (await db.scalars(select(m.WorldOwnEntry).filter_by(there="1"))).one()
        assert stored.title == "a" + "x" * 499 and stored.url is None
        told = select(m.WorldOwnPerson.mail, m.WorldOwnPerson.domain)
        assert {tuple(row) for row in await db.execute(told)} == {
            ("max@kunde.de", "kunde.de"),
            ("eva@gmail.com", None),
            (None, None),
        }
        # Again, and one that was moved out of the window.
        again = OwnChange("1", "mail", "Short \ud800", NOW)
        assert await put(db, of, [again, OwnChange("2", "appointment", "Fair", NOW + moved)])
        rows = (await db.execute(select(m.WorldOwnEntry.id, m.WorldOwnEntry.title))).all()
        assert [tuple(row) for row in rows] == [(stored.id, "Short ?")]
        assert (await db.execute(told)).all() == []
        of.state = "off"
        assert not await put(db, of, [first])
