"""`directory.read.people`: who is told, once each, and with what."""

from __future__ import annotations

import dataclasses
import datetime as dt
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.directory.hiding import entry_key, hide, settle
from oc8.directory.read import Colleague, people
from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm, firm

pytestmark = pytest.mark.asyncio

ANNA = "anna@acme.test"
NOW = dt.datetime(2026, 12, 27, tzinfo=dt.UTC)


async def test_a_colleague_is_these_fields_and_no_more(acme: Firm) -> None:
    member = await acme.member("Anna", ANNA)
    entry = await acme.fetched("Ben", department="Sales", job_title="Lead", mail="ben@acme.test")
    assert {field.name for field in dataclasses.fields(Colleague)} == {
        "id",
        "name",
        "department",
        "job_title",
    }
    assert await acme.shown() == [("Anna", None, None), ("Ben", "Sales", "Lead")]
    # An id of the rows would say who has access to oc8, and since when.
    told = [one.id for one in await acme.people()]
    assert not {member, entry} & set(told)
    assert told == [one.id for one in await acme.people()]
    assert {one.version for one in told} == {4}


async def test_the_id_does_not_say_that_somebody_got_access(acme: Firm) -> None:
    await acme.fetched("Anna", mail=ANNA)
    [before] = await acme.people()
    await acme.member("Anna", ANNA)
    assert await acme.people() == [before]


# ---------------------------------------------------------------------- one person


async def test_a_member_and_their_entry_are_one(acme: Firm) -> None:
    linked = await acme.member("Anna K.")
    await acme.fetched("Anna Klein", member_id=linked, department="Sales")
    await acme.member("Ben M.", " Ben@ACME.test ")
    await acme.fetched("Ben Maier", mail="ben@acme.test", job_title="Buyer")
    assert await acme.shown() == [("Anna Klein", "Sales", None), ("Ben Maier", None, "Buyer")]


async def test_two_with_the_same_name_are_two(acme: Firm) -> None:
    await acme.member("Anna Klein", ANNA)
    await acme.fetched("Anna Klein", department="Sales", mail="anna.klein@acme.test")
    await acme.entry("Anna Klein", department="IT")
    assert sorted(await acme.shown(), key=str) == [
        ("Anna Klein", "IT", None),
        ("Anna Klein", "Sales", None),
        ("Anna Klein", None, None),
    ]


@pytest.mark.parametrize(
    "how", ["linked", "by mail", "one each", "over the typed one", "no member"]
)
async def test_what_was_typed_fills_only_what_the_fetched_one_leaves_empty(
    acme: Firm, how: str
) -> None:
    anna = None
    if how != "no member":
        anna = await acme.member("Anni", None if how == "over the typed one" else ANNA)
    by_link: dict[str, Any] = {"member_id": anna}
    by_mail: dict[str, Any] = {"mail": ANNA}
    typed, fetched = {
        "linked": (by_link, by_link),
        "by mail": (by_mail, by_mail),
        "one each": (by_link, by_mail),
        "over the typed one": (by_link | by_mail, by_mail),
        "no member": (by_mail, by_mail),
    }[how]
    await acme.entry("Anna", department="Typed", job_title="Lead", **typed)
    await acme.fetched("Anna Klein", department="Sales", **fetched)
    assert await acme.shown() == [("Anna Klein", "Sales", "Lead")]
    assert await acme.shown("typed") == []


async def test_the_link_goes_before_the_address(acme: Firm) -> None:
    anna = await acme.member("Anna", ANNA)
    await acme.fetched("Anna Klein", member_id=anna, mail="other@acme.test")
    await acme.fetched("Reception", mail=ANNA)
    assert await acme.shown() == [("Anna Klein", None, None), ("Reception", None, None)]


async def test_an_address_that_is_not_one_persons_joins_nobody(acme: Firm) -> None:
    await acme.member("Info", "info@acme.test")
    await acme.fetched("Ben", mail="info@acme.test")
    await acme.fetched("Carl", mail="info@acme.test")
    await acme.member("Dora", "shop@acme.test")
    await acme.member("Emil", "shop@acme.test")
    await acme.fetched("Shop", mail="shop@acme.test")
    names = [name for name, _, _ in await acme.shown()]
    assert names == ["Ben", "Carl", "Dora", "Emil", "Info", "Shop"]


@pytest.mark.parametrize("two", ["hand", "microsoft"])
async def test_an_address_two_entries_have_joins_neither(acme: Firm, two: str) -> None:
    one = "hand" if two == "microsoft" else "microsoft"
    await acme.entry("Anna", one, mail=ANNA)
    await acme.entry("Ben", two, mail=ANNA, department="Sales")
    await acme.entry("Carl", two, mail=ANNA)
    names = [("Anna", None, None), ("Ben", "Sales", None), ("Carl", None, None)]
    assert await acme.shown() == names


async def test_rows_without_an_address_are_not_one(acme: Firm) -> None:
    await acme.member("Anna", None)
    await acme.member("Ben", " ")
    await acme.entry("Carl")
    await acme.fetched("Dora")
    assert [name for name, _, _ in await acme.shown()] == ["Anna", "Ben", "Carl", "Dora"]


# ------------------------------------------------------------------ who is not told


@pytest.mark.parametrize("source", ["hand", "microsoft"])
@pytest.mark.parametrize("how", ["linked", "by mail"])
async def test_a_hidden_entry_hides_the_person(acme: Firm, how: str, source: str) -> None:
    anna = await acme.member("Anna", ANNA)
    link = {"member_id": anna} if how == "linked" else {"mail": ANNA}
    await acme.entry("Anna Klein", source, hidden=True, **link)
    other = "hand" if source == "microsoft" else "microsoft"
    await acme.entry("Anna K.", other, mail=ANNA, department="Sales")
    assert await acme.shown() == []


@pytest.mark.parametrize("hidden", ["hand", "microsoft"])
@pytest.mark.parametrize("account", [True, False])
async def test_a_hidden_address_hides_everybody_who_has_it(
    acme: Firm, hidden: str, account: bool
) -> None:
    if account:
        await acme.member("Anna", ANNA)
    await acme.entry("Anna K.", hidden, mail=ANNA, hidden=True)
    for source in ("hand", "microsoft"):
        for name in ("Anna Klein", "A. Klein"):
            await acme.entry(name, source, mail=ANNA)
    await acme.fetched("Ben")
    assert await acme.shown() == [("Ben", None, None)]


async def test_hiding_goes_on_over_what_is_the_same_person(acme: Firm) -> None:
    """Hidden by one address, a link leads to the member, and theirs to the next entry."""
    anna = await acme.member("Anna", ANNA)
    await acme.fetched("A. K.", mail="old@acme.test", hidden=True)
    await acme.entry("Anna K.", member_id=anna, mail="old@acme.test")
    await acme.fetched("Anna Klein", mail=ANNA)
    await acme.fetched("A. Klein", mail=ANNA)
    assert await acme.shown() == []


async def test_a_linked_member_is_hidden_by_an_address_too(acme: Firm) -> None:
    anna = await acme.member("Anna", ANNA)
    await acme.fetched("Anna Klein", member_id=anna)
    await acme.fetched("Reception", mail=ANNA, hidden=True)
    assert await acme.shown() == []


async def test_a_hidden_one_without_an_address_hides_nobody_else(acme: Firm) -> None:
    await acme.fetched("Anna", hidden=True)
    await acme.entry("Ben", hidden=True)
    await acme.member("Carl", None)
    await acme.entry("Dora")
    await acme.fetched("Emil")
    assert [name for name, _, _ in await acme.shown()] == ["Carl", "Dora", "Emil"]


async def test_a_typed_entry_goes_with_its_removed_member(acme: Firm) -> None:
    anna = await acme.member("Anna", ANNA, deleted_at=NOW)
    await acme.entry("Anna Klein", member_id=anna, department="Sales")
    assert await acme.shown() == []


@pytest.mark.parametrize("how", ["linked", "by mail"])
async def test_a_fetched_one_stays_and_takes_nothing_of_the_typed_one(acme: Firm, how: str) -> None:
    anna = await acme.member("Anna", ANNA, deleted_at=NOW)
    link: dict[str, Any] = {"member_id": anna} if how == "linked" else {"mail": ANNA}
    await acme.fetched("Anna Klein", department="Sales", **link)
    typed = uuid.uuid4()
    await acme.entry("Anni", there=str(typed), member_id=anna, mail=ANNA, job_title="Typed")
    assert await acme.shown() == [("Anna Klein", "Sales", None)]
    # Hidden is hidden, whoever was removed.
    async with acme.app_session(acme.tenant) as db:
        await hide(db, acme.tenant, entry_key("hand", str(typed)))
    assert await acme.shown() == []


@pytest.mark.parametrize("name", ["", "  ", ANNA, f"Anna <{ANNA}>", ANNA.upper()])
async def test_a_member_named_by_their_address_is_not_told(acme: Firm, name: str) -> None:
    await acme.member(name, ANNA)
    assert await acme.shown() == []
    await acme.fetched("Anna Klein", mail=ANNA)
    assert await acme.shown() == [("Anna Klein", None, None)]


BLANK = ("\t\n", "\u00a0", "\u200b", "\u2060 \ufeff", "\u3164", "\x01", "\u202e")


@pytest.mark.parametrize("name", BLANK)
async def test_no_blank_rows(acme: Firm, name: str) -> None:
    await acme.member(name, ANNA)
    await acme.fetched(name)
    assert await acme.shown() == []


async def test_no_address_in_any_field(acme: Firm) -> None:
    """Whatever the table has: the one who tells looks again."""
    await acme.fetched("Ben", department=ANNA, job_title=f"Lead, ask {ANNA.upper()}")
    await acme.fetched("Carl", department="Sales @ Berlin", job_title="\u200b")
    await acme.fetched(f"Dora {ANNA}")
    assert await acme.shown() == [("Ben", None, None), ("Carl", "Sales @ Berlin", None)]
    assert await acme.shown("anna") == []


async def test_nobody_while_it_is_off(app_session: AppSessionFactory) -> None:
    closed = await firm(app_session, on=False)
    await closed.member("Anna", ANNA)
    await closed.fetched("Ben")
    assert await closed.shown() == []


async def test_nobody_of_another_organisation(
    acme: Firm, app_session: AppSessionFactory, pg_url: str
) -> None:
    other = await firm(app_session)
    await other.member("Theirs", ANNA)
    await other.fetched("Theirs too", mail=ANNA)
    await acme.member("Anna", ANNA)
    assert await acme.shown() == [("Anna", None, None)]
    await acme.entry("Anna", mail=ANNA)
    # Nor without the row security.
    engine = create_async_engine(pg_url.replace("psycopg2", "asyncpg"))
    async with AsyncSession(engine) as db:
        bound = "SELECT set_config('app.tenant_id', :id, true)"
        await db.execute(text(bound), {"id": str(acme.tenant)})
        tenants = m.DirectoryPerson.tenant_id
        both = select(func.count(tenants.distinct())).where(
            tenants.in_([acme.tenant, other.tenant])
        )
        assert await db.scalar(both) == 2
        found = await people(db, text=None, after=None, limit=200)
        assert [one.name for one in found.items] == ["Anna"]
    await engine.dispose()
    # Nor by a link that should not be there.
    await acme.fetched("Carl", member_id=await other.member("Theirs again"))
    assert await acme.shown() == [("Anna", None, None), ("Carl", None, None)]


async def test_no_department_of_oc8_is_told(acme: Firm) -> None:
    anna = await acme.member("Anna")
    async with acme.app_session(acme.tenant) as db:
        for kind, owner in (("standard", None), ("assistant", None), ("personal", anna)):
            frame = {"closed": True}
            row = m.Department(
                tenant_id=acme.tenant, name=kind, frame=frame, kind=kind, owner_member_id=owner
            )
            db.add(row)
            await db.flush()
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=acme.tenant,
                    member_id=anna,
                    department_id=row.id,
                    seat_role="dept_viewer",
                )
            )
    assert await acme.shown() == [("Anna", None, None)]
    assert await acme.shown("personal") == []


# --------------------------------------------------------------- searching, paging


async def test_searching(acme: Firm) -> None:
    await acme.fetched("Anna Klein", department="Sales 100%", job_title="Team_lead")
    await acme.fetched("Ben Maier", department="Sales 1000", job_title="Teamlead", mail=ANNA)
    for wanted, names in {
        "": ["Anna Klein", "Ben Maier"],
        "KLEIN": ["Anna Klein"],
        "klein sales": ["Anna Klein"],
        "sales": ["Anna Klein", "Ben Maier"],
        "teamlead": ["Ben Maier"],
        "100%": ["Anna Klein"],
        "team_lead": ["Anna Klein"],
        "%": ["Anna Klein"],
        "_": ["Anna Klein"],
        "\\": [],
        "klein maier": [],
        "acme": [],
        "microsoft": [],
        "a\0b": [],
    }.items():
        assert [name for name, _, _ in await acme.shown(wanted)] == names, wanted


async def test_what_is_not_shown_is_not_found(acme: Firm) -> None:
    await acme.member("Anna Geheim", ANNA)
    await acme.fetched("Anna Klein", mail=ANNA)
    assert await acme.shown("geheim") == []


async def test_only_the_first_eight_words_count(acme: Firm) -> None:
    """Each costs time for everybody there is."""
    await acme.fetched("Anna Klein")
    assert len(await acme.shown("a n n a k l e")) == 1
    assert len(await acme.shown("a n n a k l e x")) == 0
    assert len(await acme.shown("a n n a k l e i x")) == 1


async def test_page_by_page_everybody_once(acme: Firm) -> None:
    for name in ("anna", "Anna", "Anna", "Ben", "Özil", "Zoe"):
        await acme.fetched(name)
    seen, after = list[Colleague](), None
    async with acme.app_session(acme.tenant) as db:
        while True:
            page = await people(db, text=" n  ", after=after, limit=1)
            seen += page.items
            if (after := page.next) is None:
                break
            assert len(page.items) == 1
    assert [one.name.lower() for one in seen] == ["anna", "anna", "anna", "ben"]
    assert len({one.id for one in seen}) == 4


async def test_a_cursor_is_for_its_question(acme: Firm, app_session: AppSessionFactory) -> None:
    for name in ("Anna", "Ben"):
        await acme.fetched(name)
    other = await firm(app_session)
    async with acme.app_session(acme.tenant) as db:
        after = (await people(db, text=None, after=None, limit=1)).next
        assert after is not None and "nna" not in after
        for text_, cursor in (("n", after), (None, after[:-4]), (None, "x"), (None, "é")):
            with pytest.raises(ValueError):
                await people(db, text=text_, after=cursor, limit=1)
    async with app_session(other.tenant) as db:
        with pytest.raises(ValueError):
            await people(db, text=None, after=after, limit=1)


async def test_twenty_thousand_within_a_second(acme: Firm) -> None:
    many = range(20_000)
    async with acme.app_session(acme.tenant) as db:
        await db.execute(
            insert(m.OrgMember),
            [
                {
                    "id": uuid7(),
                    "tenant_id": acme.tenant,
                    "subject": f"s{n}",
                    "subject_uuid": uuid.uuid4(),
                    "display_name": f"Member {n}",
                    "email": f"p{n}@acme.test",
                }
                for n in many
            ],
        )
        await db.execute(
            insert(m.DirectoryPerson),
            [
                {
                    "id": uuid7(),
                    "tenant_id": acme.tenant,
                    "source": source,
                    "there": f"{n}",
                    "name": f"Person {n}",
                    "department": f"Team {n % 50}",
                    "mail": f"p{n}@acme.test",
                }
                for n in many
                for source in ("hand", "microsoft")
            ],
        )
    asked: list[tuple[str | None, int]] = [(None, 200), ("person 19999", 1), ("nobody", 0)]
    await _in_time(acme, asked)
    # Some hidden, and one address that thousands have.
    row = m.DirectoryPerson
    async with acme.app_session(acme.tenant) as db:
        await db.execute(
            insert(m.DirectoryHidden),
            [
                {"tenant_id": acme.tenant, "person": uuid7(), "key": entry_key("hand", str(n))}
                for n in range(77, 20_000, 100)
            ],
        )
        await _settled_in_time(db, acme)
        await db.execute(update(row).where(row.there.like("%5")).values(mail="info@acme.test"))
    await _in_time(acme, asked)
    async with acme.app_session(acme.tenant) as db:
        await hide(db, acme.tenant, entry_key("hand", "5"))
        await _settled_in_time(db, acme)
    await _in_time(acme, [*asked, ("person 19995", 0), ("person 19996", 1)])


async def _settled_in_time(db: AsyncSession, acme: Firm) -> None:
    begun = time.perf_counter()
    await settle(db, acme.tenant)
    took = time.perf_counter() - begun
    print(f"settle: {took:.2f}s")
    assert took < 5


async def _in_time(acme: Firm, asked: list[tuple[str | None, int]]) -> None:
    async with acme.app_session(acme.tenant) as db:
        for wanted, count in asked:
            begun = time.perf_counter()
            page = await people(db, text=wanted, after=None, limit=200)
            took = time.perf_counter() - begun
            print(f"{wanted}: {took:.2f}s")
            assert len(page.items) == count
            assert took < 1
        # What else this transaction asks is planned as ever.
        assert await db.scalar(text("SHOW enable_nestloop")) == "on"
