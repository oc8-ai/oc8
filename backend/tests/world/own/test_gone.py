"""What was read of a member's own goes with its reason, and nothing else does."""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text

from oc8 import models as m
from oc8.config import get_settings
from oc8.connections.revoke import delete_credential_with_secrets, revoke_oauth_connection
from oc8.copilot.profile import offboard_member
from oc8.credentials.service import update_credential
from oc8.db.session import bind_member, tenant_session
from oc8.secrets.service import store_secret
from oc8.world.own.gone import account_changed, empty, forget_login, forget_member
from oc8.world.own.gone import prune as prune_own
from oc8.world.own.sources import switch_off, switch_on
from oc8.world.own.store import OwnChange, Participant, put, remove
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


async def test_who_edits_a_mailbox_has_its_row_first(
    acme: Company, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As its removal does. Then what was read with it, and then its secrets."""
    monkeypatch.setattr("oc8.credentials.service.store_secret", store_secret)
    kek = base64.b64encode(bytes(32)).decode()
    monkeypatch.setattr(get_settings(), "secret_kek", kek, raising=False)
    anna = await acme.person("anna")
    mailbox = await acme.credential(owner=anna)
    async with acme.app_session(acme.tenant) as db:
        await source(db, await db.get_one(m.Credential, mailbox), account="reader")

    async def edits(**values: str) -> None:
        # As in the app: nothing is written before it says so.
        async with tenant_session(acme.tenant) as db:
            await update_credential(
                db, tenant_id=acme.tenant, credential_id=mailbox, field_values=values
            )

    await edits(password="old")
    async with acme.app_session(acme.tenant) as other:
        row = select(m.Credential.id).where(m.Credential.id == mailbox)
        await other.execute(row.with_for_update(key_share=True))
        waiting = asyncio.create_task(edits(password="new", url="https://other.acme.test"))
        await asyncio.sleep(0.5)
        assert not waiting.done()
        await bind_member(other, anna)
        for held in (m.WorldOwnSource.id, m.Secret.id):
            # An error if the edit has one.
            assert (await other.scalars(select(held).with_for_update(nowait=True))).all()
    await asyncio.wait_for(waiting, 10)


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


async def test_nothing_a_sender_writes_stops_a_page(
    acme: Company, caplog: pytest.LogCaptureFixture
) -> None:
    """What can be kept of an entry is; two of them never become one."""
    anna = await acme.person("anna")
    secret = "GEHEIM"
    # Long, and not to be compressed.
    noise = "".join(uuid.uuid4().hex for _ in range(300))
    long_a, long_b = noise + "a", noise + "b"

    def mail(there: Any, title: Any = secret, **fields: Any) -> OwnChange:
        return OwnChange(
            **{"there": there, "kind": "mail", "title": title, "starts_at": NOW} | fields
        )

    ids = ["a", "a ", " a", "a\0", "a\ud800", "a?", long_a, long_b]
    people = [
        Participant(f"{noise}@kunde.example", "Long", "from"),
        Participant("max@kunde.example", noise + "\0\ud800", "to"),
        Participant("m\0ax\ud800@kunde.example", "Broken", "to"),
        Participant(f"max@{noise}.example", "Far", "to"),
        Participant(f"max@{'a.' * 5000}example", "Deep", "to"),
        Participant(12, "Number", "to"),  # type: ignore[arg-type]
        Participant(None, None, "bcc"),  # type: ignore[arg-type]
        None,
    ]
    worse = [
        mail(None),
        mail(""),
        mail("naive", starts_at=NOW.replace(tzinfo=None)),
        mail("no time", starts_at=None),
        mail("wrong kind", kind="secret"),
        mail("first day", starts_at=dt.datetime.min.replace(tzinfo=dt.UTC), all_day=True),
        mail("last day", ends_at=dt.datetime.max.replace(tzinfo=dt.UTC), all_day=True),
    ]
    async with acme.app_session(acme.tenant) as db:
        of = await source(db, await login(db, acme.tenant, anna))
        odd = mail("odd", None, place=noise, thread=noise, url="\0", people=people)
        assert await put(db, of, [*(mail(id_) for id_ in ids), odd, *worse, mail("good")])
        rows = {row.there: row for row in await db.scalars(select(m.WorldOwnEntry))}
        assert len(rows) == len(ids) + 3
        assert {"a", "a?", "good", "odd", "last day"} <= set(rows)
        assert rows["odd"].title == "" and len(rows["odd"].place or "") == 500
        assert max(map(len, rows)) <= 500
        who = m.WorldOwnPerson
        told = {(row.name or "")[:6]: row.mail for row in await db.scalars(select(who))}
        assert told == {
            "Long": None,
            noise[:6]: "max@kunde.example",
            "Broken": None,
            "Far": None,
            "Deep": None,
            "Number": None,
        }
        # The same id is found again, and removed.
        assert await put(db, of, [mail(long_a, "Again")])
        assert await db.scalar(select(func.count()).select_from(m.WorldOwnEntry)) == len(rows)
        await remove(db, of, [long_a, "a "])
        left = set(await db.scalars(select(m.WorldOwnEntry.there)))
        assert len(left) == len(rows) - 2 and "a" in left
    counted = [record.getMessage() for record in caplog.records if "left out" in record.message]
    assert len(counted) == 1 and " 5 entries and 2 people" in counted[0]
    assert (
        secret not in caplog.text and "kunde" not in caplog.text and noise[:20] not in caplog.text
    )


EAST, WEST = (dt.timezone(dt.timedelta(hours=hours)) for hours in (14, -12))


async def _stored(db: Any, of: m.WorldOwnSource, *changes: OwnChange) -> dict[str, Any]:
    assert await put(db, of, changes)
    rows = await db.scalars(select(m.WorldOwnEntry).execution_options(populate_existing=True))
    return {row.there: (row.starts_at, row.ends_at) for row in rows}


@pytest.mark.parametrize("all_day", [False, True])
@pytest.mark.parametrize("zone", [EAST, WEST, dt.UTC])
async def test_an_appointment_without_a_sensible_end_is_kept(
    acme: Company, zone: dt.tzinfo, all_day: bool
) -> None:
    """One that runs now, however long. Of a time that is no time in UTC the driver of the
    database raises, and that for the whole page."""
    anna = await acme.person("anna")
    never, ever = (at.replace(tzinfo=zone) for at in (dt.datetime.max, dt.datetime.min))
    first, last = (dt.datetime(year, 1, 1, tzinfo=dt.UTC) for year in (1900, 2200))
    today = NOW.replace(hour=0, minute=0, second=0) if all_day else NOW
    said = today.replace(tzinfo=zone) if all_day else NOW.astimezone(zone)
    day = dt.timedelta(days=1)

    def visit(there: str, starts: dt.datetime, ends: dt.datetime | None) -> OwnChange:
        return OwnChange(there, "appointment", "Visit", starts, ends, all_day=all_day)

    async with acme.app_session(acme.tenant) as db:
        of = await source(db, await login(db, acme.tenant, anna))
        found = await _stored(
            db,
            of,
            visit("no end", said, never),
            visit("no beginning", ever, said),
            visit("neither", ever, never),
            visit("a year", said, said + 365 * day),
            # These are not now, whatever they are cut to.
            visit("long over", ever, None),
            visit("one day", never, None),
            visit("turned round", never, ever),
            visit("good", said, None),
        )
        assert found == {
            "no end": (today, last),
            "no beginning": (first, today),
            "neither": (first, last),
            "a year": (today, today + 365 * day),
            "good": (today, today + day if all_day else None),
        }
        # One that is moved out of all time goes.
        assert set(await _stored(db, of, visit("good", never, None))) == set(found) - {"good"}


async def test_what_a_stranger_writes_stops_nothing(acme: Company) -> None:
    """Each field of an invitation at its extremes, with a healthy entry behind it."""
    anna = await acme.person("anna")
    noise = "".join(uuid.uuid4().hex for _ in range(4_000))
    texts: list[Any] = [
        *(None, "", " ", "\0", "a\0b", "\ud800", "\udfffx\ud800", "\U0010ffff" * 501, "\x01\x7f"),
        *(noise, "\u202e" + noise, "\u0130" * 501, "%s %(a)s :b {c} \\ ' \"", "[" * 10_000),
        *(0, -1, 2**63, 10**400, float("nan"), float("inf"), True, b"x", [], ["x"], {}, object()),
    ]
    ends = [
        at.replace(tzinfo=tz) for at in (dt.datetime.min, dt.datetime.max) for tz in (EAST, WEST)
    ]
    times: list[Any] = [
        *(*ends, dt.datetime.max, None, "", "2026", 0, 2**63, float("nan"), NOW.date()),
        dt.datetime(1, 1, 2, tzinfo=dt.UTC),
    ]
    words = [one for one in texts if isinstance(one, str)]
    mails = [f"{one}@kunde.example" for one in words] + [f"max@{one}" for one in words]
    mails += ["@", "a@b@c", "x" * 64 + "@" + ".".join(["y" * 63] * 4), "max@[::1", "max@xn--.de"]
    many = [Participant(MAX, "", "to")] * 999
    odd: list[dict[str, Any]] = [
        *({name: text} for name in ("title", "place", "url", "thread", "there") for text in texts),
        *({"url": f"https://{text}"} for text in words),
        *({name: time} for name in ("starts_at", "ends_at") for time in times),
        *({name: time, "all_day": True} for name in ("starts_at", "ends_at") for time in times),
        *({name: one} for name in ("all_day", "outgoing", "cancelled", "kind") for one in texts),
        *({"people": [Participant(mail, "Max", "from")]} for mail in (*texts, *mails)),
        *({"people": [Participant(None, name, "from")]} for name in texts),
        *({"people": [Participant(MAX, "Max", role)]} for role in texts),
        *({"people": people} for people in (None, 0, "xy", [None], many)),
    ]
    async with acme.app_session(acme.tenant) as db:
        of = await source(db, await login(db, acme.tenant, anna))
        stopped = []
        for n, fields in enumerate(odd):
            what: dict[str, Any] = {"there": "odd", "kind": "appointment", "title": "Visit"}
            what |= {"starts_at": NOW} | fields
            try:
                async with db.begin_nested():
                    assert await put(
                        db, of, [OwnChange(**what), OwnChange(f"{n}", "mail", "", NOW)]
                    )
            except Exception as exc:
                stopped.append((repr(fields)[:80], type(exc).__name__))
        assert stopped == []
        found = set(await db.scalars(select(m.WorldOwnEntry.there)))
    assert {f"{n}" for n in range(len(odd))} <= found


@pytest.mark.parametrize("changed", ["claimed_until", "account"])
async def test_a_pass_stores_only_under_its_claim_and_for_its_account(
    acme: Company, changed: str
) -> None:
    """Each alone: a claim that was cleared for the same account, and another account
    where there was no claim to clear."""
    anna = await acme.person("anna")
    signed_in, of = await _signed_in(acme, anna)
    async with acme.app_session(acme.tenant) as db:
        await bind_member(db, anna)
        as_read = await db.get_one(m.WorldOwnSource, of)
        if changed == "account":
            as_read.claimed_until = None
    async with acme.app_session(acme.tenant) as db:
        if changed == "account":
            await bind_member(db, anna)
            (await db.get_one(m.WorldOwnSource, of)).account = "eva@acme.test"
        else:
            await account_changed(db, await db.get_one(m.OAuthConnection, signed_in))
    new = OwnChange(there="n", kind="mail", title="New", starts_at=NOW)
    async with acme.app_session(acme.tenant) as db:
        assert not await put(db, as_read, [new])
        await bind_member(db, anna)
        assert not await db.scalar(select(m.WorldOwnEntry.id).filter_by(there="n"))


@pytest.mark.parametrize("what", ["off", "login", "account", "member"])
async def test_what_empties_a_source_waits_for_the_page_that_is_being_stored(
    acme: Company, what: str
) -> None:
    anna = await acme.person("anna")
    signed_in, of = await _signed_in(acme, anna)

    async def emptied() -> None:
        async with acme.app_session(acme.tenant) as db:
            if what == "off":
                await bind_member(db, anna)
                await switch_off(db, await db.get_one(m.WorldOwnSource, of))
            elif what == "member":
                await offboard_member(db, tenant_id=acme.tenant, member_id=anna)
            elif what == "login":
                await login_removed(db, await db.get_one(m.OAuthConnection, signed_in))
            else:
                await account_changed(db, await db.get_one(m.OAuthConnection, signed_in))

    async with acme.app_session(acme.tenant) as passing:
        await bind_member(passing, anna)
        as_read = await passing.get_one(m.WorldOwnSource, of)
        new = OwnChange(there="n", kind="mail", title="New", starts_at=NOW)
        assert await put(passing, as_read, [new])
        beside = asyncio.create_task(emptied())
        await asyncio.sleep(0.5)
        assert not beside.done()
    await asyncio.wait_for(beside, timeout=20)
    assert (await _left(acme, anna))[1:] == [0, 0]


async def test_nobody_is_bound_after_a_deletion(acme: Company) -> None:
    anna = await acme.person("anna")
    first, of = await _signed_in(acme, anna)
    second, _ = await _signed_in(acme, anna, "second@acme.test")
    async with acme.app_session(acme.tenant) as db:

        async def seen() -> int:
            return await db.scalar(select(func.count()).select_from(m.WorldOwnSource)) or 0

        one = await db.get_one(m.OAuthConnection, first)
        two = await db.get_one(m.OAuthConnection, second)
        await bind_member(db, anna)
        row = await db.get_one(m.WorldOwnSource, of)
        assert await seen() == 2
        for step in (
            lambda: login_edited(db, one),
            lambda: account_changed(db, one),
            lambda: empty(db, row),
            lambda: switch_off(db, row),
            lambda: switch_on(db, row, now=NOW),
            lambda: forget_login(db, two),
            lambda: prune_own(db, tenant_id=acme.tenant, now=NOW),
            lambda: forget_member(db, tenant_id=acme.tenant, member_id=anna),
        ):
            await bind_member(db, anna)
            assert await seen()
            await step()
            assert await seen() == 0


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
