"""`directory.read.people`: who is told, once each, and with what."""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
import time
import uuid

import pytest
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.directory.hiding import entry_key, hide, settle
from oc8.directory.read import Colleague, people
from oc8.directory.store import FetchedPerson, entries, replace_fetched
from tests.conftest import AppSessionFactory
from tests.directory.rows import Firm, firm
from tests.world.test_read import statements

pytestmark = pytest.mark.asyncio

ANNA = "anna@acme.test"
NOW = dt.datetime(2026, 12, 27, tzinfo=dt.UTC)


async def test_a_colleague_is_these_fields_and_no_more(acme: Firm) -> None:
    member = await acme.member("Anna", ANNA)
    entry = await acme.fetched("Ben", department="Sales", job_title="Lead", member_id=member)
    assert {field.name for field in dataclasses.fields(Colleague)} == {
        "id",
        "name",
        "department",
        "job_title",
    }
    await acme.entry("Carl")
    assert await acme.shown() == [("Ben", "Sales", "Lead"), ("Carl", None, None)]
    # An id of the rows would say who has access to oc8, and since when.
    told = [one.id for one in await acme.people()]
    assert not {member, entry} & set(told)
    assert told == [one.id for one in await acme.people()]
    assert {one.version for one in told} == {4}


async def test_the_id_does_not_say_that_somebody_got_access(acme: Firm) -> None:
    entry = await acme.fetched("Anna")
    [before] = await acme.people()
    member = await acme.member("Anna", ANNA)
    async with acme.app_session(acme.tenant) as db:
        (await db.get_one(m.DirectoryPerson, entry)).member_id = member
    assert await acme.people() == [before]


# ---------------------------------------------------------------------- one person


async def test_a_member_and_their_entry_are_one(acme: Firm) -> None:
    anna, ben = await acme.member("Anna K."), await acme.member("Ben M.")
    await acme.fetched("Anna Klein", member_id=anna, department="Sales")
    await acme.entry("Ben Maier", member_id=ben, job_title="Buyer")
    assert await acme.shown() == [("Anna Klein", "Sales", None), ("Ben Maier", None, "Buyer")]


async def test_nobody_is_one_by_their_name(acme: Firm) -> None:
    await acme.member("Anna Klein", ANNA)
    await acme.entry("Anna Klein", department="IT")
    assert sorted(await acme.shown(), key=str) == [
        ("Anna Klein", "IT", None),
        ("Anna Klein", None, None),
    ]
    await acme.fetched("Anna Klein", department="Sales")
    assert sorted(await acme.shown(), key=str) == [
        ("Anna Klein", "IT", None),
        ("Anna Klein", "Sales", None),
    ]


async def test_what_was_typed_fills_only_what_the_fetched_one_leaves_empty(acme: Firm) -> None:
    anna = await acme.member("Anni", ANNA)
    await acme.entry("Anna", department="Typed", job_title="Lead", member_id=anna)
    await acme.fetched("Anna Klein", department="Sales", member_id=anna)
    assert await acme.shown() == [("Anna Klein", "Sales", "Lead")]
    assert await acme.shown("typed") == []


async def test_members_are_the_list_until_somebody_was_fetched(acme: Firm) -> None:
    anna = await acme.member("Anna")
    await acme.member("Ben")
    await acme.entry("Carl")
    names = [name for name, _, _ in await acme.shown()]
    assert names == ["Anna", "Ben", "Carl"]
    # One that nobody sees is one too: who is hidden cannot be told by it.
    await acme.fetched("Dora", hidden=True)
    assert [name for name, _, _ in await acme.shown()] == ["Carl"]
    await acme.entry("Anna K.", member_id=anna)
    assert [name for name, _, _ in await acme.shown()] == ["Anna K.", "Carl"]


# ------------------------------------------------------------------ who is not told


@pytest.mark.parametrize("source", ["hand", "microsoft"])
async def test_a_hidden_entry_hides_the_person(acme: Firm, source: str) -> None:
    anna = await acme.member("Anna", ANNA)
    other = "hand" if source == "microsoft" else "microsoft"
    await acme.entry("Anna K.", other, member_id=anna, department="Sales")
    await acme.entry("Anna Klein", source, member_id=anna, hidden=True)
    assert await acme.shown() == []


async def test_a_hidden_one_hides_nobody_else(acme: Firm) -> None:
    await acme.entry("Anna", hidden=True)
    await acme.entry("Anna")
    await acme.member("Anna", None)
    assert await acme.shown() == [("Anna", None, None)] * 2


async def test_a_typed_entry_goes_with_its_removed_member(acme: Firm) -> None:
    anna = await acme.member("Anna", ANNA, deleted_at=NOW)
    await acme.entry("Anna Klein", member_id=anna, department="Sales")
    assert await acme.shown() == []


async def test_a_fetched_one_stays_and_takes_nothing_of_the_typed_one(acme: Firm) -> None:
    anna = await acme.member("Anna", ANNA, deleted_at=NOW)
    await acme.fetched("Anna Klein", department="Sales", member_id=anna)
    typed = uuid.uuid4()
    await acme.entry("Anni", there=str(typed), member_id=anna, job_title="Typed")
    assert await acme.shown() == [("Anna Klein", "Sales", None)]
    # Hidden is hidden, whoever was removed.
    async with acme.app_session(acme.tenant) as db:
        await hide(db, acme.tenant, entry_key("hand", str(typed)))
    assert await acme.shown() == []


@pytest.mark.parametrize("name", ["", "  ", ANNA, f"Anna <{ANNA}>", ANNA.upper()])
async def test_a_member_named_by_their_address_is_not_told(acme: Firm, name: str) -> None:
    anna = await acme.member(name, ANNA)
    assert await acme.shown() == []
    await acme.fetched("Anna Klein", member_id=anna)
    assert await acme.shown() == [("Anna Klein", None, None)]


BLANK = (
    "\t\n",
    "\u00a0",
    "\u200b",
    "\u2060 \ufeff",
    "\u3164",
    "\x01",
    "\u202e",
    "\u200d" * 200 + "Anna",
)


@pytest.mark.parametrize("name", BLANK)
async def test_no_blank_rows(acme: Firm, name: str) -> None:
    await acme.member(name, ANNA)
    assert await acme.shown() == []


async def test_no_address_in_any_field(acme: Firm) -> None:
    persons = [
        FetchedPerson("b", "Ben", ANNA, f"Lead, ask {ANNA.upper()}"),
        FetchedPerson("c", "Carl", "Sales @ Berlin", "\u200b"),
        FetchedPerson("d", f"Dora {ANNA}"),
    ]
    async with acme.app_session(acme.tenant) as db:
        await replace_fetched(db, acme.tenant, "microsoft", persons)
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
    await other.fetched("Theirs too")
    await acme.member("Anna", ANNA)
    assert await acme.shown() == [("Anna", None, None)]
    await acme.entry("Ben")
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
        assert [one.name for one in found.items] == ["Anna", "Ben"]
    await engine.dispose()
    # Nor by a link that should not be there.
    await acme.fetched("Carl", member_id=await other.member("Theirs again"))
    assert await acme.shown() == [("Ben", None, None), ("Carl", None, None)]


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
    await acme.fetched("Ben Maier", department="Sales 1000", job_title="Teamlead")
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
    anna = await acme.member("Anna Geheim", ANNA)
    await acme.fetched("Anna Klein", member_id=anna)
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


async def test_nothing_stored_is_cleaned_again(acme: Firm) -> None:
    """That was done when it was written. Done for everybody there is, whatever the page,
    it took nearly all of the time. Only what members call themselves is looked at."""
    works = r"\b(?:translate|regexp_\w+|replace|btrim|strpos|left)\(+(?:\w+\(+)*([\w.]+)"
    async with acme.app_session(acme.tenant) as db:
        for wanted in ("", "anna sales"):
            for ask, looked_at in (
                (people(db, text=wanted, after=None, limit=1), {"org_member.display_name"}),
                (entries(db, acme.tenant, text=wanted, after=None, limit=1), set()),
            ):
                with statements() as made:
                    await ask
                [asked] = [one for one in made if "directory_person" in one and "LIMIT" in one]
                assert set(re.findall(works, asked)) == looked_at
                assert not re.search(r"directory_person\.\w+ !?~ ", asked)


async def test_a_long_name_does_not_end_in_a_space(acme: Firm) -> None:
    await acme.member("A" * 199 + " Klein")
    assert await acme.shown() == [("A" * 199, None, None)]


async def test_twenty_thousand_within_a_second(acme: Firm) -> None:
    many = range(20_000)
    members = [uuid7() for _ in many]
    async with acme.app_session(acme.tenant) as db:
        await db.execute(
            insert(m.OrgMember),
            [
                {
                    "id": members[n],
                    "tenant_id": acme.tenant,
                    "subject": f"s{n}",
                    "subject_uuid": uuid.uuid4(),
                    "display_name": f"Person {n}",
                }
                for n in many
            ],
        )
    asked: list[tuple[str | None, int]] = [(None, 200), ("person 19999", 1), ("nobody", 0)]
    await _in_time(acme, asked)
    async with acme.app_session(acme.tenant) as db:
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
                    "member_id": members[n],
                }
                for n in many
                for source in ("hand", "microsoft")
            ],
        )
    await _in_time(acme, asked)
    async with acme.app_session(acme.tenant) as db:
        await db.execute(
            insert(m.DirectoryHidden),
            [
                {"tenant_id": acme.tenant, "key": entry_key("hand", str(n))}
                for n in range(0, 20_000, 2)
            ],
        )
        await _settled_in_time(db, acme)
        await _settled_in_time(db, acme)
    await _in_time(acme, [*asked, ("person 19998", 0)])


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
