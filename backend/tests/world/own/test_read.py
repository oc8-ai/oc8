"""Who gets a member's own appointments and mails, and what these say of the map."""

from __future__ import annotations

import datetime as dt
import itertools
import re
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import insert, select, text, true

import oc8
from oc8 import models as m
from oc8.data_rights.pins import less_oscars_own
from oc8.data_rights.touched import member_of
from oc8.db.session import owner_session
from oc8.world.own import OWN_MARK
from oc8.world.own import read as own_read
from oc8.world.own.read import MOST_THINGS, OwnFound, entries
from oc8.world.sight import WorldSight, world_sight
from tests.world.chart import NOW, Chart
from tests.world.own.rows import entry, login, source

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

MAX = "max@kunde.example"


async def _feed(chart: Chart, owner: uuid.UUID, **fields: Any) -> m.WorldOwnSource:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        signed_in = await login(db, chart.acme.tenant, owner, fields.get("account", ""))
        return await source(db, signed_in, **fields)


async def _entry(chart: Chart, of: m.WorldOwnSource, *mails: str, **fields: Any) -> uuid.UUID:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return (await entry(db, of, *mails, **fields)).id


async def _read(
    chart: Chart, who: uuid.UUID, of: uuid.UUID | None = None, **asked: Any
) -> OwnFound:
    async with chart.asks(who) as (db, sight):
        return await entries(db, sight, member_id=of or who, **asked)


async def _titles(chart: Chart, who: uuid.UUID, **asked: Any) -> list[str]:
    return [one.title for one in (await _read(chart, who, **asked)).entries]


# --------------------------------------------------------------------------- whose


async def test_only_the_member_gets_them(chart: Chart) -> None:
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    await chart.acme.change(m.OrgMember, chart.acme.admin, all_departments=True)

    async def others() -> list[OwnFound]:
        asks = [(who, of) for who in (ben, chart.acme.admin) for of in (anna, who)]
        return [await _read(chart, who, of) for who, of in asks]

    before = await others()
    await _entry(chart, await _feed(chart, anna), MAX, place="Room 1", url="https://x.example/1")
    [found] = (await _read(chart, anna)).entries
    assert (found.title, found.place, found.url) == ("Lunch", "Room 1", "https://x.example/1")
    assert found.account == f"{anna}@acme.test"
    assert [(who.name, who.mail, who.role) for who in found.people] == [("max", MAX, "with")]
    assert before == await others()
    assert all(found.entries == [] and found.next is None for found in before)


async def test_nobody_known_gets_nothing(chart: Chart) -> None:
    from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED

    anna = await chart.person("anna")
    await _entry(chart, await _feed(chart, anna))
    for asker in (AUTOMATIC, OUTSIDE, UNIDENTIFIED):
        async with chart.asks(asker) as (db, sight):
            assert (await entries(db, sight, member_id=anna)).entries == []
    await chart.acme.change(m.OrgMember, anna, deleted_at=NOW)
    assert await _titles(chart, anna) == []


async def test_no_agent_but_oscar_is_answered_for_the_member(chart: Chart) -> None:
    from oc8.agent.assistant import get_or_create_assistant

    anna = await chart.person("anna", "contacts")
    ref = await chart.ref("Kunde")
    await chart.key(ref, "mail", MAX)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        oscar = await get_or_create_assistant(db, tenant_id=chart.acme.tenant)
    nora = await chart.acme.agent(await chart.acme.team("Agents"))
    mine = await chart.acme.agent(await chart.acme.personal(anna))

    async def told(agent: m.Agent) -> list[OwnFound]:
        async with chart.asks(anna, agent) as (db, sight):
            assert sight.member_id == anna
            return [await entries(db, sight, member_id=anna, ref_id=of) for of in (None, ref)]

    before = [await told(agent) for agent in (nora, mine)]
    await _entry(chart, await _feed(chart, anna), MAX)
    assert [await told(agent) for agent in (nora, mine)] == before
    assert all(found.entries == [] for some in before for found in some)
    assert [len(found.entries) for found in await told(oscar)] == [1, 1]


async def test_without_the_own_login_nothing_is_theirs(chart: Chart) -> None:
    """A run that may not use what is the person's own."""
    anna = await chart.person("anna")
    ask = [{"own_login": own_login} for own_login in (False, True)]

    async def told(**how: Any) -> OwnFound:
        async with chart.asks(anna, **how) as (db, sight):
            return await entries(db, sight, member_id=anna)

    before = await told(**ask[0])
    await _entry(chart, await _feed(chart, anna), MAX)
    assert await told(**ask[0]) == before and before.entries == []
    assert len((await told(**ask[1])).entries) == 1


async def test_nobody_is_bound_after_an_answer(chart: Chart) -> None:
    anna = await chart.person("anna", "contacts")
    ref = await chart.ref("Kunde")
    await chart.key(ref, "mail", MAX)
    await _entry(chart, await _feed(chart, anna), MAX)
    async with chart.asks(anna) as (db, sight):
        for of in (None, ref):
            assert len((await entries(db, sight, member_id=anna, ref_id=of)).entries) == 1
            assert list(await db.scalars(select(m.WorldOwnEntry))) == []


@pytest.mark.parametrize("without", ["row-level security", "the query"])
async def test_the_query_and_the_database_each_hold_alone(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, without: str
) -> None:
    anna, ben = await chart.person("anna"), await chart.person("ben")
    await _entry(chart, await _feed(chart, anna), title="Anna's")
    await _entry(chart, await _feed(chart, ben), title="Ben's")
    if without == "the query":
        monkeypatch.setattr(own_read, "_theirs", lambda *_: (true(), true()))
        assert await _titles(chart, ben) == ["Ben's"]
        return
    async with chart.asks(ben) as (_, sight):
        pass
    # The owner of the tables is held by no policy.
    async with owner_session() as db:
        await db.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(chart.acme.tenant)}
        )
        assert len(list(await db.scalars(select(m.WorldOwnEntry)))) >= 2
        found = await entries(db, sight, member_id=ben)
        assert [one.title for one in found.entries] == ["Ben's"]


async def test_a_system_asked_in_between_ends_the_binding_and_not_the_answer(
    chart: Chart,
) -> None:
    """Asking with an own login gives the connection back: the transaction is another."""
    firm = await chart.ref("Kunde")
    await chart.key(firm, "domain", "kunde.example")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    await _entry(chart, await _feed(chart, anna), MAX)
    found = await _read(chart, anna, ref_id=firm)
    assert chart.bridge.calls
    [one] = found.entries
    assert [thing.name for thing in one.things] == ["Kunde"] and len(one.people) == 1


# ---------------------------------------------------------------- the shared map


@pytest.mark.parametrize("rule", ["mail", "domain"])
async def test_a_visible_record_with_the_address_is_named(chart: Chart, rule: str) -> None:
    ref = await chart.ref("Kunde")
    await chart.key(ref, rule, MAX if rule == "mail" else "kunde.example")
    anna = await chart.person("anna", "contacts")
    feed = await _feed(chart, anna)
    at = await _entry(chart, feed, MAX)
    await _entry(chart, feed, "eva@other.example")
    for found in (await _read(chart, anna), await _read(chart, anna, ref_id=ref)):
        [one] = [one for one in found.entries if one.id == at]
        assert [(t.ref_id, t.name, t.kind) for t in one.things] == [(ref, "Kunde", "company")]
        assert found.made_from == {OWN_MARK(anna), chart.entry("contacts")}
    assert [one.id for one in found.entries] == [at]


async def test_what_another_record_of_the_thing_is_known_by_counts(chart: Chart) -> None:
    await chart.on("desk")
    one, other = await chart.ref("Kunde"), await chart.ref("Kunde", system="desk")
    await chart.join(one, other)
    await chart.key(other, "mail", MAX)
    anna = await chart.person("anna", "contacts", desk=True)
    ben = await chart.person("ben", "contacts")
    for who in (anna, ben):
        await _entry(chart, await _feed(chart, who), MAX)
    assert await _titles(chart, anna, ref_id=one) == ["Lunch"]
    # He does not see that one.
    assert await _titles(chart, ben, ref_id=one) == []


@pytest.mark.parametrize(
    ("why", "own_login"),
    # A release opens every field.
    [("hidden", False), ("hidden", True), ("closed", True), ("free mail", False)],
)
async def test_a_match_nobody_may_know_of_leaves_no_trace(
    chart: Chart, why: str, own_login: bool
) -> None:
    """Byte for byte the answer there is without the key, also at the thing itself, and
    the systems are asked as often."""
    mail = "max@gmail.com" if why == "free mail" else MAX
    seen, hidden = await chart.ref("Seen"), await chart.ref("S1", "sale.order")
    ref = hidden if why == "hidden" else seen
    anna = await chart.person("anna", *([] if own_login else ["contacts"]))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(seen)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        feed = await source(db, await login(db, chart.acme.tenant, anna))
        one = await entry(db, feed, mail)
        if why == "free mail":
            # As `store` has it.
            person = (await db.scalars(select(m.WorldOwnPerson))).one()
            assert person.entry_id == one.id
            person.domain = None

    async def told() -> tuple[str, list[str]]:
        answers = []
        chart.bridge.calls.clear()
        for asked in (None, ref):
            await chart.forget()
            answers.append(repr(await _read(chart, anna, ref_id=asked)))
        return "\n".join(answers), chart.bridge.sent()

    if why == "closed":
        chart.bridge.unknown_fields = {"email", "website"}
    without, calls = await told()
    assert "Lunch" in without
    rule = "domain" if why == "free mail" else "mail"
    await chart.key(ref, rule, "gmail.com" if why == "free mail" else mail)
    if why != "hidden" and own_login:
        await chart.opens(seen)
    answer, called = await told()
    assert answer == without
    assert len(called) == len(calls)
    if why == "free mail":
        return
    # It is the right that is missing, not the match.
    if why == "closed":
        chart.bridge.unknown_fields = set()
    ben = await chart.person("ben", "contacts", "sales")
    await _entry(chart, await _feed(chart, ben), mail)
    assert "ThingName" in repr(await _read(chart, ben))
    if why == "closed":
        assert "ThingName" in (await told())[0]


async def _many(chart: Chart, count: int, rule: str, value: str, **fields: Any) -> None:
    """Records of the area "sales" with this key."""
    refs = [
        {
            "id": uuid.uuid4(),
            "tenant_id": chart.acme.tenant,
            "source_id": chart.sources["odoo"],
            "entity": "sale.order",
            "record_id": str(1_000_000 + n),
            "kind": "order",
            "entry": chart.entry("sales"),
            "name": f"Hidden {n}",
            "changed_there": NOW,
            **fields,
        }
        for n in range(count)
    ]
    keys = [
        {
            "id": uuid.uuid4(),
            "tenant_id": chart.acme.tenant,
            "ref_id": ref["id"],
            "rule": rule,
            "value": value,
        }
        for ref in refs
    ]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(insert(m.WorldRef), refs)
        await db.execute(insert(m.WorldKey), keys)


@pytest.mark.parametrize("own_login", [True, False])
@pytest.mark.parametrize("rule", ["mail", "domain"])
async def test_no_number_of_hidden_records_changes_the_answer(
    chart: Chart, rule: str, own_login: bool
) -> None:
    """Newer ones with the same address or domain: not by a word, nor by what is asked."""
    seen = await chart.ref("Seen", changed_there=NOW - dt.timedelta(days=9))
    await chart.key(seen, rule, MAX if rule == "mail" else "kunde.example")
    anna = await chart.person("anna", *([] if own_login else ["contacts"]))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(seen)
    await _entry(chart, await _feed(chart, anna), MAX, "eva@kunde.example")

    async def told() -> tuple[str, int]:
        chart.bridge.calls.clear()
        await chart.forget()
        return repr(await _read(chart, anna)), len(chart.bridge.calls)

    before = await told()
    assert "Seen" in before[0] and (before[1] > 0) is own_login
    await _many(chart, 2000, "domain", "kunde.example")
    await _many(chart, 300, "mail", MAX, entity="crm.lead", kind="deal")
    assert await told() == before


async def test_a_domain_of_too_many_names_nothing_and_harms_no_other(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the person's own login would have to be asked about is bounded. A domain that
    does not fit is left out whole: a part of it would hang on which are newer."""
    monkeypatch.setattr(own_read, "_MOST_LOOKED_AT", 50)
    big, small, near = [await chart.ref(name) for name in ("Big", "Small", "Near")]
    await chart.key(big, "domain", "big.example")
    await chart.key(small, "domain", "small.example")
    await chart.key(near, "mail", "max@big.example")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(big, small, near)
    await _entry(
        chart, await _feed(chart, anna), "max@big.example", "eva@small.example", title="Both"
    )

    async def named() -> list[str]:
        await chart.forget()
        [one] = (await _read(chart, anna)).entries
        return [thing.name for thing in one.things]

    assert await named() == ["Near", "Big", "Small"]
    await _many(chart, 60, "domain", "big.example")
    assert await named() == ["Near", "Small"]
    # Whoever has it released is not asked for anything, and sees it as before.
    ben = await chart.person("ben", "contacts")
    await _entry(chart, await _feed(chart, ben), "max@big.example")
    [one] = (await _read(chart, ben)).entries
    assert [thing.name for thing in one.things] == ["Near", "Big"]


async def test_a_hidden_thing_is_answered_as_an_unknown_one(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    await chart.key(order, "mail", MAX)
    anna = await chart.person("anna", "contacts")
    await _entry(chart, await _feed(chart, anna), MAX)
    hidden = await _read(chart, anna, ref_id=order)
    assert hidden == await _read(chart, anna, ref_id=uuid.uuid4())
    assert hidden.entries == []


async def test_the_records_named_are_bounded_the_nearest_first(chart: Chart) -> None:
    for n in range(MOST_THINGS + 2):
        await chart.key(await chart.ref(f"Branch {n:02}"), "domain", "kunde.example")
    max_ = await chart.ref("Max")
    await chart.key(max_, "mail", MAX)
    anna = await chart.person("anna", "contacts")
    await _entry(chart, await _feed(chart, anna), MAX, "eva@kunde.example")
    [one] = (await _read(chart, anna)).entries
    names = [thing.name for thing in one.things]
    assert names == ["Max", *(f"Branch {n:02}" for n in range(MOST_THINGS - 1))]


# -------------------------------------------------------------------- what is asked


async def test_the_window_what_was_cancelled_and_what_is_off(chart: Chart) -> None:
    anna = await chart.person("anna")
    feed = await _feed(chart, anna)
    off = await _feed(chart, anna, state="off", account="second@acme.test")
    day = dt.timedelta(days=1)
    for title, of, starts, ends, fields in (
        ("mail", feed, -89 * day, None, {"kind": "mail"}),
        ("old mail", feed, -91 * day, None, {"kind": "mail"}),
        ("long", feed, -120 * day, -89 * day, {}),
        ("over", feed, -92 * day, -91 * day, {}),
        ("ahead", feed, 179 * day, 179 * day, {}),
        ("far", feed, 181 * day, 181 * day, {}),
        ("cancelled", feed, day, 2 * day, {"cancelled": True}),
        ("off", off, day, 2 * day, {}),
    ):
        ends_at = NOW + ends if ends is not None else None
        await _entry(chart, of, title=title, starts_at=NOW + starts, ends_at=ends_at, **fields)
    assert await _titles(chart, anna) == ["ahead", "mail", "long"]
    assert await _titles(chart, anna, kinds=["mail"]) == ["mail"]


async def test_an_all_day_one_is_at_its_day_wherever_the_owner_is(chart: Chart) -> None:
    anna = await chart.person("anna")
    feed = await _feed(chart, anna)
    midnight = NOW.replace(hour=0, minute=0, second=0)
    days = [midnight + dt.timedelta(days=n) for n in range(4)]
    await _entry(chart, feed, title="fair", starts_at=days[1], ends_at=days[2], all_day=True)
    await _entry(
        chart, feed, title="call", starts_at=days[1], ends_at=days[1] + dt.timedelta(minutes=5)
    )
    for hours in (-8, 0, 2, 13):
        there = dt.timezone(dt.timedelta(hours=hours))
        local = [day.replace(tzinfo=there) for day in days]
        found = [await _titles(chart, anna, since=a, until=b) for a, b in itertools.pairwise(local)]
        assert ["fair" in one for one in found] == [False, True, False], hours
        # A moment, which is on another day there.
        assert ["call" in one for one in found].index(True) == (0 if hours < 0 else 1), hours


async def test_words_and_pages(chart: Chart) -> None:
    anna = await chart.person("anna")
    feed = await _feed(chart, anna)
    await _entry(chart, feed, MAX, title="Offer 100%", place="Bonn")
    await _entry(chart, feed, title="Offer 1000", starts_at=NOW - dt.timedelta(hours=1))
    await _entry(chart, feed, title="Other", starts_at=NOW - dt.timedelta(hours=1))
    assert await _titles(chart, anna, text="offer KUNDE.example bonn") == ["Offer 100%"]
    assert await _titles(chart, anna, text="100%") == ["Offer 100%"]
    assert await _titles(chart, anna, text="offer other") == []
    every, after = [], None
    while True:
        page = await _read(chart, anna, after=after, limit=1)
        every += [one.title for one in page.entries]
        if (after := page.next) is None:
            break
    assert every == await _titles(chart, anna) and len(every) == 3


async def test_the_first_eight_different_words_count(chart: Chart) -> None:
    anna = await chart.person("anna")
    feed = await _feed(chart, anna)
    words = "a1 b2 c3 d4 e5 f6 g7 h8"
    await _entry(chart, feed, title=words)
    assert await _titles(chart, anna, text=f"{words} missing") == [words]
    assert await _titles(chart, anna, text="a1 A1 " * 20 + "missing") == []
    # The eighth still does.
    assert await _titles(chart, anna, text=words.replace("h8", "missing")) == []


async def test_the_limit_is_for_the_entries_and_their_people_together(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the first question left of the time is all the second one has."""
    anna = await chart.person("anna")
    await _entry(chart, await _feed(chart, anna), MAX, title="Lunch")
    theirs = own_read._theirs
    monkeypatch.setattr(own_read, "_says", lambda *_: text("pg_sleep(0.4) IS NOT NULL"))
    monkeypatch.setattr(own_read, "MOST_S", 0.6)
    async with chart.asks(anna) as (db, sight):
        assert (await entries(db, sight, member_id=anna, text="lunch")).entries

        def slow(sight: WorldSight, member_id: uuid.UUID, table: Any) -> Any:
            of = theirs(sight, member_id, table)
            slowly = text("pg_sleep(0.4) IS NOT NULL")
            return (*of, slowly) if table is m.WorldOwnPerson else of

        monkeypatch.setattr(own_read, "_theirs", slow)
        with pytest.raises(own_read.TooBroad):
            await entries(db, sight, member_id=anna, text="lunch")


@pytest.mark.parametrize("there", [True, False])
async def test_a_search_that_takes_too_long_ends_and_says_nothing_of_it(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, there: bool
) -> None:
    anna = await chart.person("anna")
    feed = await _feed(chart, anna)
    if there:
        await _entry(chart, feed, title="Lunch")
    monkeypatch.setattr(own_read, "_says", lambda *_: text("pg_sleep(5) IS NULL"))
    monkeypatch.setattr(own_read, "MOST_S", 0.2)
    async with chart.asks(anna) as (db, sight):
        await db.execute(text("SET LOCAL statement_timeout = '7s'"))
        began = time.monotonic()
        if there:
            with pytest.raises(own_read.TooBroad) as raised:
                await entries(db, sight, member_id=anna, text="lunch")
            assert str(raised.value) == "" and raised.value.__cause__ is None
        else:
            assert (await entries(db, sight, member_id=anna, text="lunch")).entries == []
        assert time.monotonic() - began < 3
        # The caller's transaction is as it was: usable, bound to nobody, its own limit.
        assert await db.scalar(text("SHOW statement_timeout")) == "7s"
        assert list(await db.scalars(select(m.WorldOwnEntry))) == []


# ------------------------------------------------------------------------ the mark


async def test_the_mark_is_its_members_and_goes_with_delegated_work(chart: Chart) -> None:
    from oc8.agent.assistant import get_or_create_assistant
    from oc8.data_rights.asker import Asker

    anna, ben = await chart.person("anna"), await chart.person("ben")
    mark = OWN_MARK(anna)
    assert mark == f"oc8/personal:member:{anna}" and member_of(mark) == anna
    assert (await _read(chart, anna)).made_from == frozenset(), "there is nothing"
    await _entry(chart, await _feed(chart, anna))
    assert mark in (await _read(chart, anna)).made_from
    assert mark not in (await _read(chart, ben, anna)).made_from
    nora = await chart.acme.agent(await chart.acme.team("Agents"))
    mine = await chart.acme.agent(await chart.acme.personal(anna))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        oscar = await get_or_create_assistant(db, tenant_id=chart.acme.tenant)
        run = m.AgentRun(tenant_id=chart.acme.tenant, agent_id=oscar.id, state="running")
        db.add(run)
        await db.flush()
        assert await less_oscars_own(db, run, {mark}) == {mark}
        for who, agent, holds in (
            (anna, None, True),
            (anna, oscar, True),
            (anna, nora, False),
            (anna, mine, False),
            (ben, None, False),
        ):
            for own_login in (True, False):
                sight = await world_sight(
                    db, asker=Asker("person", who), agent=agent, own_login=own_login
                )
                assert (mark in sight.marks) is holds


# --------------------------------------------------------------------- the only door

#: The package, the tables, their migration, and the list that keeps them out of a backup.
NAMES_THEM = {
    "backend/src/oc8/models/__init__.py",
    "backend/src/oc8/models/world_own.py",
    "backend/src/oc8/backup/tables.py",
    "backend/migrations/versions/0197_world_own.py",
    "backend/migrations/versions/0199_world_own_chat.py",
    *(
        f"backend/src/oc8/world/own/{name}.py"
        for name in ("store", "read", "gone", "sources", "sync")
    ),
}


async def test_nothing_else_names_the_tables() -> None:
    root = Path(oc8.__file__).parents[3]
    named = re.compile(r"world_own_(source|entry|person)|WorldOwn(Source|Entry|Person)", re.I)
    found = {
        str(path.relative_to(root))
        for where in ("backend/src", "backend/migrations", "capas")
        for path in (root / where).rglob("*.py")
        if not {"tests", "node_modules", ".venv"} & set(path.parts)
        and named.search(path.read_text())
    }
    assert found == NAMES_THEM
