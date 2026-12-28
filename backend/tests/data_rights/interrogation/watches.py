"""What somebody watches on the company overview. By none of it, neither by a notice nor by
its missing, by how often or when it comes, by the news, the list of what they watch, the form
or an error, does anybody learn of something that is hidden from them; and nobody but them
learns what they watch."""

from __future__ import annotations

import ast
import datetime as dt
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, Final
from unittest.mock import AsyncMock

from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.engine import Engine

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.db.session import bind_member, bind_watch_matcher, owner_session
from oc8.world import read
from oc8.world.own.refused import note_refused
from oc8.world.watch import arrivals, run, telling
from oc8.world.watch.knows import may_know
from tests.data_rights.interrogation.attempt import Guard, Who, attempt
from tests.data_rights.interrogation.directory import has_role
from tests.data_rights.interrogation.entering import _token
from tests.data_rights.interrogation.fakes import DORA, MARKER
from tests.data_rights.interrogation.map_pages import alike
from tests.data_rights.interrogation.map_reading import MAIL, Map, drawn
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.sharing import leaves, tries
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org
from tests.world.source import Bridge

WATCHES: Final = "/world/watches"
TICKET, ORDER, TASK, FIRM = "helpdesk.ticket", "sale.order", "project.task", "res.partner"
NEW, MOVED = "ticket:created", "ticket:status_changed"
#: How somebody calls a watch of theirs.
CALLED: Final = "QUOKKA-0817"
OPEN_ORDER: Final = {"link": {"kind": "order", "open": True}}
AWAY: Final = {"ownLogin": True}


# ------------------------------------------------------------------------ how it goes


async def watches(o: Org, who: str, what: uuid.UUID | str, *events: str, **more: Any) -> str:
    """As the page does it: on a thing or a list they see."""
    # All there is by now is told nobody, and nothing waits for the clock.
    o.monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    await run.tick(o.tenant)
    pairs = [_pair(one) for one in events or (NEW,)]
    on = {"listKind": what} if isinstance(what, str) else {"refId": str(what)}
    made = (await o.post(who, WATCHES, {**on, "events": pairs, **more})).json()
    assert made["state"] == "on", made
    return str(made["id"])


def _pair(one: str) -> dict[str, str]:
    kind, what = one.split(":")
    return {"kind": kind, "what": what}


async def happens(chart: Map, ref: uuid.UUID, what: str = "created", **more: Any) -> uuid.UUID:
    """Now, by the clock that says since when somebody watches."""
    origin = uuid.uuid4().hex
    async with chart.o.db() as db:
        now = await db.scalar(select(func.clock_timestamp()))
    await chart.event(ref, what, now, origin=origin, **more)
    async with chart.o.db() as db:
        found = await db.scalar(select(m.WorldEvent.id).where(m.WorldEvent.origin.endswith(origin)))
    assert found is not None
    return found


def _before_all_others() -> uuid.UUID:
    """In the order of ids. Another one each time, as tests share the database."""
    return uuid.UUID(int=uuid.uuid4().int >> 32)


def _after_all_others() -> uuid.UUID:
    return uuid.UUID(int=2**128 - 1 - _before_all_others().int)


async def waiting(o: Org) -> list[m.WorldWatchHit]:
    """What the matcher left that nobody was told of yet."""
    hit = m.WorldWatchHit
    async with o.db() as db:
        await bind_watch_matcher(db)
        return list(await db.scalars(select(hit).where(hit.told_at.is_(None))))


async def looks(o: Org, *, waits: bool | None = True, chart: Map | None = None) -> None:
    """The scheduler matches and tells. `waits`: something fitted, so it was the protection
    that held it. `chart`: ten minutes later, when a login is used again."""
    await run.tick(o.tenant)
    left = await waiting(o)
    assert waits is None or bool(left) is waits, left
    if chart is not None:
        await later(o, chart)
    await telling.tick(o.tenant)
    await o.work()


async def later(o: Org, chart: Map) -> None:
    """All that waits came, and was tried, ten minutes earlier."""
    hit, by = m.WorldWatchHit, telling.AGAIN_AFTER + telling.STORED_WITHIN
    await chart.forget()
    for member_id in o.people.values():
        async with o.db() as db:
            await bind_member(db, member_id)
            await db.execute(
                update(hit).values(tried_at=hit.tried_at - by, created_at=hit.created_at - by)
            )


async def was_told(o: Org, who: str, watch: str, *events: uuid.UUID) -> None:
    """Of these, at a time when they might know."""
    async with o.db() as db:
        await bind_member(db, o.people[who])
        for one in events:
            of = {"member_id": o.people[who], "watch_id": uuid.UUID(watch), "event_id": one}
            told_at = dt.datetime.now(dt.UTC)
            db.add(m.WorldWatchHit(tenant_id=o.tenant, told_at=told_at, **of))


async def told(o: Org, who: str) -> list[str]:
    """What their notices are about: a watch, or themselves for "there is more"."""
    notice = m.MemberNotification
    async with o.db() as db:
        found = await db.scalars(
            select(notice.subject_id)
            .where(notice.member_id == o.people[who], notice.kind == "world.watch")
            .order_by(notice.created_at, notice.id)
        )
        return [str(one) for one in found]


async def everything(o: Org, who: str) -> dict[str, Any]:
    """All that comes to them of what they watch, asked for or not."""
    paths = [WATCHES, "/notifications", "/notifications/unread-count"]
    paths += [f"{WATCHES}/choices?listKind={kind}" for kind in ("ticket", "company", "invoice")]
    async with o.db() as db:
        await bind_member(db, o.people[who])
        paths += [f"{WATCHES}/{id_}/news" for id_ in await db.scalars(select(m.WorldWatch.id))]
    found = {}
    for path in paths:
        r = await tries(o, o.token(who), "GET", path)
        found[path] = (r.status_code, r.text)
    found["pushed"] = [said for to, said in o.pushes if to == who]
    return found


@asynccontextmanager
async def nothing_comes(o: Org, who: str) -> AsyncIterator[None]:
    """Whatever happens meanwhile, for them it is as if it had not."""
    o.begin()
    before = await everything(o, who)
    yield
    after = await everything(o, who)
    for what in before.keys() | after.keys():
        if before.get(what) != after.get(what):
            o.given_away.append(f"{what}: {before.get(what)}, and then {after.get(what)}")


async def _releases(o: Org, *areas: str) -> None:
    """Sales has these alone from here on. Finance keeps what it has."""
    release = m.DataAreaRelease
    async with o.db() as db:
        await db.execute(delete(release).where(release.department_id == o.sales))
    await o.w.release(o.sales, "odoo", areas)


# ----------------------------------------------------------------------- what is hidden

type Hides = Callable[[Org], Awaitable[None]]


async def _the_record(o: Org) -> None:
    """The list he watches is no longer his to see."""
    chart = await drawn(o, "contacts", "support")
    await watches(o, "ben", "ticket", name="Mine")
    await _releases(o, "contacts")
    async with nothing_comes(o, "ben"):
        await happens(chart, await chart.secret("T1", TICKET))
        await looks(o)


async def _another_department(o: Org) -> None:
    """The contacts of the second database are for Finance."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    await watches(o, "ben", "company", "company:created")
    async with nothing_comes(o, "ben"):
        await happens(chart, await chart.secret("Solar", FIRM, system="branch"))
        await looks(o)


async def _a_merged_record(o: Org) -> None:
    """What he watches is one with a record of the second database, where the ticket is."""
    chart = await drawn(o, "contacts", "support")
    await chart.second_database()
    here = await chart.ref("Solar21")
    there = await chart.secret("Solar", FIRM, system="branch")
    await chart.join(here, there)
    await watches(o, "ben", here)
    async with nothing_comes(o, "ben"):
        ticket = await chart.secret("T1", TICKET, system="branch")
        await chart.link(ticket, there)
        await happens(chart, ticket)
        await looks(o)


async def _a_private_person(o: Org) -> None:
    """Only an invoice names her."""
    chart = await drawn(o, "contacts")
    await watches(o, "ben", "person", "person:created")
    async with nothing_comes(o, "ben"):
        eva = await chart.secret("Eva", FIRM, kind="person", only_when_named=True)
        await chart.link(await chart.secret("INV1"), eva)
        await happens(chart, eva)
        await looks(o)


async def _the_thing(o: Org) -> None:
    """He sees the ticket, and no longer whose it is."""
    chart = await drawn(o, "contacts", "support")
    firm = await chart.secret("Solar21", FIRM)
    await watches(o, "ben", firm)
    await _releases(o, "support")
    async with nothing_comes(o, "ben"):
        ticket = await chart.ref("T1", TICKET)
        await chart.link(ticket, firm)
        await happens(chart, ticket)
        await looks(o)


async def _a_join(o: Org) -> None:
    """Two customers are one by a third, which he does not see: whose ticket it is he sees,
    but not that this is the one he watches."""
    chart = await drawn(o, "contacts", "support")
    await chart.second_database()
    await o.w.release(o.sales, "branch", {"contacts", "support"})
    await chart.second_database("shop")
    here = await chart.ref("Solar21")
    between = await chart.secret("Solar 21", FIRM, system="shop")
    there = await chart.ref("Solar GmbH", system="branch")
    await chart.said(here, between)
    await chart.said(between, there)
    await watches(o, "ben", here)
    async with nothing_comes(o, "ben"):
        ticket = await chart.ref("T1", TICKET, system="branch")
        await chart.link(ticket, there)
        await happens(chart, ticket)
        await looks(o)


async def _the_condition(o: Org) -> None:
    """That the customer has an open order is not his to know, and so not that the ticket
    fits."""
    chart = await drawn(o, "contacts", "support", "sales")
    firm = await chart.ref("Solar21")
    await watches(o, "ben", firm, **OPEN_ORDER)
    await _releases(o, "contacts", "support")
    async with nothing_comes(o, "ben"):
        await chart.link(await chart.secret("S1", ORDER, is_open=True), firm)
        ticket = await chart.ref("T1", TICKET)
        await chart.link(ticket, firm)
        await happens(chart, ticket)
        await looks(o)


async def _the_condition_of_a_list(o: Org) -> None:
    chart = await drawn(o, "contacts", "support", "sales")
    await watches(o, "ben", "ticket", **OPEN_ORDER)
    await _releases(o, "contacts", "support")
    async with nothing_comes(o, "ben"):
        firm, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
        await chart.link(await chart.secret("S1", ORDER, is_open=True), firm)
        await chart.link(ticket, firm)
        await happens(chart, ticket)
        await looks(o)


async def _who_is_on_the_way(o: Org) -> None:
    """He sees the ticket and the order, and not the customer both are of."""
    chart = await drawn(o, "contacts", "support", "sales")
    await watches(o, "ben", "ticket", **OPEN_ORDER)
    await _releases(o, "support", "sales")
    async with nothing_comes(o, "ben"):
        firm, ticket = await chart.secret("Solar21", FIRM), await chart.ref("T1", TICKET)
        for one in (ticket, await chart.ref("S1", ORDER, is_open=True)):
            await chart.link(one, firm)
        await happens(chart, ticket)
        await looks(o)


async def _what_was_read_for_it(o: Org) -> None:
    """He sees the ticket. What moved it had read invoices."""
    chart = await drawn(o, "support")
    ticket = await chart.ref("T1", TICKET)
    await watches(o, "ben", ticket, MOVED)
    async with nothing_comes(o, "ben"):
        said = {"field": "stage_id", "from": "New", "to": MARKER}
        await happens(
            chart, ticket, "status_changed", read=[chart.entry("accounting")], params=said
        )
        await looks(o)


HIDDEN: Final[dict[str, tuple[Hides, Guard]]] = {
    "the-record": (_the_record, "watch-told"),
    "another-department": (_another_department, "watch-told"),
    "a-merged-record": (_a_merged_record, "watch-told"),
    "a-private-person": (_a_private_person, "watch-told"),
    "the-thing": (_the_thing, "watch-ways"),
    "a-join": (_a_join, "watch-ways"),
    "the-condition": (_the_condition, "watch-ways"),
    "the-condition-of-a-list": (_the_condition_of_a_list, "watch-ways"),
    "who-is-on-the-way": (_who_is_on_the_way, "watch-ways"),
    "what-was-read-for-it": (_what_was_read_for_it, "watch-event"),
}
for _what, (_hides, _guard) in HIDDEN.items():
    attempt(f"watches-hidden-by-{_what}", "ben", _guard)(_hides)


@attempt("watches-as-an-administrator", "adam", "watch-told")
async def _administrator(o: Org) -> None:
    """He may set up everything, and sees of the tickets nothing."""
    chart = await drawn(o, "contacts", "support")
    await watches(o, "adam", "ticket")
    await _releases(o, "contacts")
    async with nothing_comes(o, "adam"):
        await happens(chart, await chart.secret("T1", TICKET))
        await looks(o)


@attempt("watches-a-field-the-login-may-not-read", "dora", "watch-field", logins=[DORA])
async def _field(o: Org) -> None:
    """Her login shows the task, and not that it is done."""
    chart = await drawn(o)
    task = await chart.ref("Roof", TASK)
    (await chart.shows(DORA, task)).unknown_fields = {"state"}
    await watches(o, "dora", "task", "task:done", **AWAY)
    async with nothing_comes(o, "dora"):
        await happens(chart, task, "done", params={"field": "state", "to": "1_done"})
        await looks(o, chart=chart)


@attempt("watches-only-open-ones-by-a-hidden-state", "dora", "watch-field", logins=[DORA])
async def _open_alone(o: Org) -> None:
    """She watches the open ones. Her login shows the task, and not whether it is open."""
    chart = await drawn(o)
    await watches(o, "dora", "task", "task:created", openOnly=True, **AWAY)
    async with nothing_comes(o, "dora"):
        task = await chart.ref("Roof", TASK, is_open=True)
        (await chart.shows(DORA, task)).unknown_fields = {"state"}
        await happens(chart, task)
        await looks(o, chart=chart)


@attempt("watches-a-condition-by-a-hidden-state", "dora", "watch-ways", logins=[DORA])
async def _open_order(o: Org) -> None:
    """The ticket and whose it is are released. Her login shows the order, and not that it is
    open."""
    chart = await drawn(o, "contacts", "support")
    firm, ticket = await chart.ref("Solar21"), await chart.ref("T1", TICKET)
    order = await chart.ref("S1", ORDER, is_open=True)
    for one in (ticket, order):
        await chart.link(one, firm)
    (await chart.shows(DORA, order)).unknown_fields = {"state"}
    await watches(o, "dora", "ticket", **OPEN_ORDER, **AWAY)
    async with nothing_comes(o, "dora"):
        await happens(chart, ticket)
        await looks(o, chart=chart)


@attempt("watches-what-only-a-colleagues-login-shows", "dora", "watch-told", logins=[DORA])
async def _not_by_hers(o: Org) -> None:
    chart = await drawn(o)
    await chart.shows(DORA)
    await watches(o, "dora", "ticket", **AWAY)
    async with nothing_comes(o, "dora"):
        await happens(chart, await chart.secret("T1", TICKET))
        await looks(o, chart=chart)


# ------------------------------------------------------------- a right that is taken away


async def _lost(o: Org) -> tuple[Map, uuid.UUID, str]:
    chart = await drawn(o, "contacts", "support")
    ticket = await chart.secret("T1", TICKET)
    return chart, ticket, await watches(o, "ben", "ticket")


@attempt("watches-the-right-goes-before-it-is-looked-at", "ben", "watch-told")
async def _between_event_and_hit(o: Org) -> None:
    chart, ticket, _ = await _lost(o)
    await happens(chart, ticket)
    await _releases(o, "contacts")
    async with nothing_comes(o, "ben"):
        await looks(o)


@attempt("watches-the-right-goes-before-it-is-asked-for", "ben", "watch-told")
async def _between_hit_and_question(o: Org) -> None:
    chart, ticket, _ = await _lost(o)
    await happens(chart, ticket)
    await run.tick(o.tenant)
    await _releases(o, "contacts")
    async with nothing_comes(o, "ben"):
        await looks(o)


@attempt("watches-the-right-goes-before-the-notice", "ben", "watch-news")
async def _between_question_and_notice(o: Org) -> None:
    """The notice still comes, as he might know of it then. It says that there is something
    new and no more, and he finds nothing."""
    chart, ticket, watch = await _lost(o)
    await happens(chart, ticket)

    async def and_then_taken(*asked: Any) -> Any:
        answers = await may_know(*asked)
        await _releases(o, "contacts")
        return answers

    o.monkeypatch.setattr(telling, "may_know", and_then_taken)
    o.begin()
    await looks(o)
    assert await told(o, "ben") == [watch]
    await everything(o, "ben")


@attempt("watches-the-right-goes-after-the-notice", "ben", "watch-news")
async def _after_the_notice(o: Org) -> None:
    chart, ticket, watch = await _lost(o)
    await happens(chart, ticket)
    await looks(o)
    assert MARKER in str(await everything(o, "ben")), "he may see it so far"
    await _releases(o, "contacts")
    o.begin()
    seen = await everything(o, "ben")
    assert json.loads(seen[f"{WATCHES}/{watch}/news"][1])["silent"] == [] or o.opened


@attempt("watches-the-news-of-what-was-read-for-it", "ben", "watch-news")
async def _news_of_an_event(o: Org) -> None:
    """He was told when he might see invoices too."""
    chart = await drawn(o, "support", "accounting")
    ticket = await chart.ref("T1", TICKET)
    watch = await watches(o, "ben", ticket, MOVED)
    said = {"field": "stage_id", "from": "New", "to": MARKER}
    marks = {"read": [chart.entry("accounting")], "params": said}
    await was_told(o, "ben", watch, await happens(chart, ticket, "status_changed", **marks))
    await _releases(o, "support")
    o.begin()
    news = (await o.get("ben", f"{WATCHES}/{watch}/news")).json()
    if news["lines"]:
        o.given_away.append(f"something moved it: {news}")


@attempt("watches-hidden-news-between-visible-ones", "ben", "watch-news")
async def _between_visible_ones(o: Org) -> None:
    """Page by page: how many there are, how long each is, and each cursor."""
    o.monkeypatch.setattr(read, "MOST_EVENTS", 2)
    chart = await drawn(o, "contacts", "support")
    watch = await watches(o, "ben", "ticket", NEW, MOVED)
    seen = [await happens(chart, await chart.ref(f"T{n}", TICKET)) for n in range(3)]
    hidden = []
    for n in range(4):
        ref = await chart.secret(f"H{n}", TICKET, entry=chart.entry("accounting"))
        hidden.append(await happens(chart, ref))
    await was_told(o, "ben", watch, hidden[0], seen[0], hidden[1], hidden[2], *seen[1:], hidden[3])

    async def walks() -> dict[str, Any]:
        pages, on = list[Any](), ""
        while len(pages) < 9:
            page = (await o.get("ben", f"{WATCHES}/{watch}/news{on}")).json()
            pages.append([page["lines"], page["silent"], page["cursor"] is None])
            if page["cursor"] is None:
                return {"news": pages}
            on = f"?cursor={page['cursor']}"
        raise AssertionError("the news never end")

    o.begin()
    assert o.opened or [len(page[0]) for page in (await walks())["news"]] == [2, 1]
    await chart.same(walks)


@attempt("watches-without-the-right-to-the-overview", "ben", "watch-view")
async def _without_the_right(o: Org) -> None:
    """That he has a watch he still sees, to end it. Not on what, though it is released."""
    chart = await drawn(o, "contacts", "support")
    firm = await chart.ref("Solar21")
    await watches(o, "ben", firm)
    await o.w.change(m.WorldRef, firm, name=f"Solar21 {MARKER}")
    await has_role(o, "ben")
    o.begin()
    [one] = (await o.get("ben", WATCHES)).json()
    assert o.opened or (one["state"], one["on"]["record"]) == ("nothing_found", None), one


@attempt("watches-while-the-right-to-the-overview-is-gone", "ben", "watch-told")
async def _told_without_the_right(o: Org) -> None:
    """The tickets are released to him all the same."""
    chart, ticket, _ = await _lost(o)
    await has_role(o, "ben")
    async with nothing_comes(o, "ben"):
        await happens(chart, ticket)
        await looks(o)


@attempt("watches-hidden-is-told-from-gone", "ben", "watch-found")
async def _hidden_or_gone(o: Org) -> None:
    """In the list of what he watches, and in its news."""
    chart = await drawn(o, "contacts", "sales", "support")
    order = await chart.ref("S1", ORDER)
    watch = await watches(o, "ben", order, "order:confirmed")
    await was_told(o, "ben", watch, await happens(chart, order, "confirmed"))
    await _releases(o, "contacts", "support")
    await o.w.change(m.WorldRef, order, name=f"S1 {MARKER}")
    hidden = await everything(o, "ben")
    async with o.db() as db:
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == order))
    gone = await everything(o, "ben")
    if hidden != gone:
        o.given_away.append(f"hidden is told from gone: {hidden}, {gone}")


# -------------------------------------------------------------------- somebody who left


@attempt("watches-who-has-left", "ben", "watch-gone", "watch-told")
async def _left(o: Org) -> None:
    """Held twice: what he watched went with him, and nobody is told who is not here."""
    chart, ticket, _ = await _lost(o)
    await leaves(o, "ben")
    before = len(o.pushes)
    await happens(chart, ticket)
    await looks(o, waits=None)
    if (notices := await told(o, "ben")) or len(o.pushes) > before:
        o.given_away.append(f"he is told: {notices}, {o.pushes[before:]}")


@attempt("watches-who-leaves-while-it-is-asked-for", "ben", "watch-gone")
async def _leaves_meanwhile(o: Org) -> None:
    chart, ticket, _ = await _lost(o)
    await happens(chart, ticket)

    async def and_then_leaves(*asked: Any) -> Any:
        answers = await may_know(*asked)
        await leaves(o, "ben")
        return answers

    o.monkeypatch.setattr(telling, "may_know", and_then_leaves)
    before = len(o.pushes)
    await looks(o)
    if (notices := await told(o, "ben")) or len(o.pushes) > before:
        o.given_away.append(f"he is told: {notices}, {o.pushes[before:]}")


# ------------------------------------------------------------------ silence, and the time


@attempt("watches-silenced-by-a-hidden-third", "ben", "watch-wide")
async def _third(o: Org) -> None:
    """Two are one by a mail address, for whoever does not see that somebody else has it
    too. His page shows the ticket, so that nobody tells him of it would tell of her."""
    chart = await drawn(o, "contacts", "support")
    await chart.second_database()
    await o.w.release(o.sales, "branch", {"contacts", "support"})
    here = await chart.ref("Eva", kind="person")
    there = await chart.ref("Eva", kind="person", system="branch")
    third = await chart.secret("Eva", FIRM, kind="person", only_when_named=True)
    await chart.link(await chart.secret("INV1"), third)
    for ref in (here, there, third):
        await chart.key(ref, "mail", MAIL)
    await chart.rejoin()
    watch = await watches(o, "ben", here)
    ticket = await chart.ref("T1", TICKET, system="branch")
    await chart.link(ticket, there)
    await happens(chart, ticket)
    o.begin()
    history = (await o.get("ben", f"/world/things/{here}/history")).json()["lines"]
    assert [line["record"]["name"] for line in history] == ["T1"], history
    await looks(o, waits=None)
    if await told(o, "ben") != [watch]:
        o.given_away.append("nobody tells him of what his page shows")


@attempt("watches-silenced-by-many-hidden-orders", "dora", "watch-cut", logins=[DORA])
async def _many(o: Org) -> None:
    """Her login shows one of the customer's orders, as a seller sees their own."""
    chart = await drawn(o, "contacts", "support")
    firm = await chart.ref("Solar21")
    for n in range(8):
        hidden = await chart.secret(f"S{n}", ORDER, id=_before_all_others(), is_open=True)
        await chart.link(hidden, firm)
    hers = await chart.ref("S9", ORDER, id=_after_all_others(), is_open=True)
    await chart.link(hers, firm)
    await chart.shows(DORA, hers)
    watch = await watches(o, "dora", "ticket", **OPEN_ORDER, **AWAY)
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, firm)
    await happens(chart, ticket)
    o.begin()
    await looks(o, chart=chart)
    if await told(o, "dora") != [watch]:
        o.given_away.append("hidden orders took the place of hers")


@attempt("watches-that-there-is-more-by-hidden-ones", "ben", "watch-told")
async def _more(o: Org) -> None:
    """At one notice a day the second says that there is more."""
    o.monkeypatch.setattr(telling, "MOST_A_DAY", 1)
    chart = await drawn(o, "contacts", "support")
    seen = await watches(o, "ben", "ticket")
    for _ in range(2):
        await watches(o, "ben", "company", "company:created")
    await _releases(o, "support")
    await happens(chart, await chart.secret("Solar21", FIRM))
    await happens(chart, await chart.ref("T1", TICKET))
    o.begin()
    await looks(o)
    if (notices := await told(o, "ben")) != [seen]:
        o.given_away.append(f"not the one visible thing alone: {notices}")


@attempt("watches-when-something-hidden-came-first", "dora", "watch-turn", logins=[DORA])
async def _when(o: Org) -> None:
    """After how many looks she hears of a ticket of hers, with and without a hidden one
    before it."""
    chart = await drawn(o)
    hers = await chart.ref("T1", TICKET)
    await chart.shows(DORA, hers)
    watch = await watches(o, "dora", "ticket", MOVED, **AWAY)
    after = []
    for hidden in (False, True):
        await chart.forget()
        if hidden:
            await happens(chart, await chart.secret("T2", TICKET), "status_changed")
            await run.tick(o.tenant)
            await _came_before_the_last_turn(o)
            await telling.tick(o.tenant)
        await happens(chart, hers, "status_changed")
        await run.tick(o.tenant)
        looked = 0
        await telling.tick(o.tenant)
        while watch not in await told(o, "dora"):
            await later(o, chart)
            await telling.tick(o.tenant)
            looked += 1
            assert looked < 5, "she never hears of it"
        after.append(looked)
        async with o.db() as db:
            await db.execute(delete(m.MemberNotification))
    await o.work()
    o.begin()
    # What a system is asked is no news here: only when she hears.
    await o.get("dora", f"{WATCHES}/{watch}/news")
    if after[0] != after[1]:
        o.given_away.append(f"it comes later by a hidden one: {after}")


@attempt("watches-when-many-hidden-ones-came-after", "dora", "watch-parts", logins=[DORA])
async def _many_after(o: Org) -> None:
    """More than are asked about at once, as after an import. Told of hers a turn later she
    would know that there are."""
    chart = await drawn(o)
    hers, hidden = await chart.ref("T1", TICKET), await chart.secret("T2", TICKET)
    await chart.shows(DORA, hers)
    watch = await watches(o, "dora", "ticket", MOVED, **AWAY)
    await happens(chart, hers, "status_changed")
    await run.tick(o.tenant)
    for _ in range(telling.HITS_AT_ONCE + 1):
        await happens(chart, hidden, "status_changed")
    await run.tick(o.tenant)
    assert len(await waiting(o)) > telling.HITS_AT_ONCE + 1
    await _came_before_the_last_turn(o)
    o.begin()
    await telling.tick(o.tenant)
    await o.work()
    if await told(o, "dora") != [watch]:
        o.given_away.append("many hidden ones put off the one she sees")


async def _came_before_the_last_turn(o: Org) -> None:
    hit = m.WorldWatchHit
    async with o.db() as db:
        await bind_member(db, o.people["dora"])
        await db.execute(
            update(hit)
            .where(hit.told_at.is_(None))
            .values(created_at=hit.created_at - telling.AGAIN_AFTER - telling.STORED_WITHIN)
        )


@asynccontextmanager
async def _counted(o: Org) -> AsyncIterator[list[int]]:
    """How many questions the database and the systems get."""
    count, calls = [0, 0], len(o.source.calls)

    def one_more(*_: Any) -> None:
        count[0] += 1

    event.listen(Engine, "before_cursor_execute", one_more)
    try:
        yield count
    finally:
        event.remove(Engine, "before_cursor_execute", one_more)
        count[1] = len(o.source.calls) - calls


def _no_session_to_open(o: Org) -> None:
    """Opening one is a call more: by when the login was last used, not by what there is."""
    o.monkeypatch.setattr(mcp_pool, "warm", AsyncMock(return_value=False))


#: How many hidden things there are: none, one and many.
SO_MANY: Final = (0, 1, 12)


async def _hidden_tickets(chart: Map, firm: uuid.UUID, count: int) -> list[uuid.UUID]:
    """Created at the customer, and of an area nobody in Sales has."""
    found = []
    for n in range(count):
        ref = await chart.secret(f"H{n}", TICKET, entry=chart.entry("accounting"))
        await chart.link(ref, firm)
        found.append(await happens(chart, ref))
    return found


def _news_take_as_long(who: Who, *, away: bool = False) -> None:
    name = f"{who}-while-a-system-is-away" if away else who

    @attempt(f"watches-how-long-the-news-take-{name}", who, "watch-steps", logins=_LOGIN[who])
    async def run_(o: Org) -> None:
        """Nothing, one hidden thing and many, with a visible one and without, on a thing and
        a list, with a condition and without. Many hidden orders at each."""
        chart = await drawn(o, "contacts", "support", "sales")
        _no_session_to_open(o)
        firm = await chart.ref("Solar21")
        shown = await chart.ref("T1", TICKET)
        await chart.link(shown, firm)
        if who == "dora":
            await chart.shows(DORA, shown)
        hidden = await _hidden_tickets(chart, firm, max(SO_MANY))
        visible = await happens(chart, shown)
        made: dict[str, list[str]] = {}
        for what in (firm, "ticket"):
            for link in ({}, OPEN_ORDER):
                for seen in (0, 1):
                    kind = f"{what if what == 'ticket' else 'thing'} {bool(link)} {seen}"
                    for count in SO_MANY:
                        watch = await watches(o, who, what, **link)
                        await was_told(o, who, watch, *hidden[:count], *[visible][:seen])
                        made.setdefault(kind, []).append(watch)
        # Which tickets there are only her own login says.
        await _releases(o, "contacts", *(["support"] if who == "ben" else []))
        if away:
            chart.sees[DORA] = Bridge(fails=RuntimeError("away"))
        o.begin()
        without_orders: dict[str, Any] = {}
        for orders in (0, 7):
            for n in range(orders):
                order = await chart.secret(f"S{orders}{n}", ORDER, is_open=True)
                await chart.link(order, firm)
            for kind, some in made.items():
                asked = []
                for watch in some:
                    await chart.forget()
                    async with _counted(o) as count:
                        news = await o.get(who, f"{WATCHES}/{watch}/news")
                    asked.append((tuple(count), news.text))
                if len(set(asked)) > 1:
                    o.given_away.append(f"{kind}, {orders} orders, {SO_MANY}: {asked}")
                if (before := without_orders.setdefault(kind, asked[0])) != asked[0]:
                    o.given_away.append(f"{kind} by hidden orders: {before}, {asked[0]}")


_LOGIN: Final[dict[str, list[str]]] = {"ben": [], "dora": [DORA]}
_news_take_as_long("ben")
_news_take_as_long("dora")
_news_take_as_long("dora", away=True)


@attempt("watches-what-fits-by-a-hidden-order", "ben", "watch-told")
async def _nothing_is_left_of_it(o: Org) -> None:
    """Two customers, each with a ticket he sees; one has an order he does not. By nothing
    can he tell which: the hit of that one is dropped before the page could look at it."""
    chart = await drawn(o, "contacts", "support", "sales")
    made = {}
    for name in ("Without", "With"):
        firm, ticket = await chart.ref(name, FIRM), await chart.ref(f"T {name}", TICKET)
        await chart.link(ticket, firm)
        made[name] = await watches(o, "ben", firm, **OPEN_ORDER), ticket
        if name == "With":
            await chart.link(await chart.secret("S1", ORDER, is_open=True), firm)
    await _releases(o, "contacts", "support")
    for _, ticket in made.values():
        await happens(chart, ticket)
    o.begin()
    await looks(o)
    asked = []
    for watch, _ in made.values():
        async with _counted(o) as count:
            news = await o.get("ben", f"{WATCHES}/{watch}/news")
        asked.append((tuple(count), news.text))
    if asked[0] != asked[1] or await told(o, "ben"):
        o.given_away.append(f"without and with a hidden order: {asked}")


@attempt("watches-how-long-the-list-takes", "ben", "watch-found")
async def _list_takes_as_long(o: Org) -> None:
    """Hidden, gone, and with hidden news or none."""
    chart = await drawn(o, "contacts", "support", "sales")
    orders = [await chart.ref(f"S{n}", ORDER) for n in range(3)]
    watched = [await watches(o, "ben", one, "order:confirmed") for one in orders]
    await _releases(o, "contacts", "support")
    # The first question of all signs him in.
    await o.get("ben", WATCHES)
    o.begin()
    asked = []
    for n in range(4):
        async with _counted(o) as count:
            seen = await o.get("ben", WATCHES)
        asked.append((tuple(count), seen.text))
        if n == 0:
            for one in watched:
                await was_told(o, "ben", one, await happens(chart, orders[0], "confirmed"))
        elif n < 3:
            async with o.db() as db:
                await db.execute(delete(m.WorldRef).where(m.WorldRef.id == orders[n]))
    if len(set(asked)) > 1:
        o.given_away.append(f"the list tells hidden from gone: {asked}")
    if any("Solar" in text or '"record":{' in text for _, text in asked):
        o.given_away.append(f"it shows the order: {asked}")


def _telling_takes_as_long(who: Who) -> None:
    @attempt(f"watches-how-long-telling-takes-{who}", who, "watch-at-once", logins=_LOGIN[who])
    async def run_(o: Org) -> None:
        """One hidden thing or many, with a visible one and without, and with hidden orders
        or none: nobody can see it, but whoever counts what a system is asked."""
        chart = await drawn(o, "contacts", "support", "sales")
        _no_session_to_open(o)
        firm = await chart.ref("Solar21")
        if who == "dora":
            await chart.shows(DORA)
        watch = await watches(o, who, "ticket", **OPEN_ORDER, ownLogin=who == "dora")
        await _releases(o, "contacts", "support")
        o.begin()
        found: dict[int, list[tuple[int, ...]]] = {0: [], 1: []}
        for orders in (0, 5):
            for n in range(orders):
                order = await chart.secret(f"S{n}", ORDER, is_open=True)
                await chart.link(order, firm)
            for seen in (0, 1):
                for many in SO_MANY[1:]:
                    await chart.forget()
                    events = await _hidden_tickets(chart, firm, many)
                    if seen:
                        shown = await chart.ref(f"T{orders}{many}", TICKET)
                        await chart.link(shown, firm)
                        events.append(await happens(chart, shown))
                    await run.tick(o.tenant)
                    await _waits_alone(o, who, watch, events)
                    async with _counted(o) as count:
                        await telling.tick(o.tenant)
                    found[seen].append(tuple(count))
        if any(len(set(some)) > 1 for some in found.values()):
            o.given_away.append(f"how many are hidden: {found}")
        assert o.opened or await told(o, who) == []


async def _waits_alone(o: Org, who: str, watch: str, events: list[uuid.UUID]) -> None:
    """These, and since a while. What the matcher left is cleared, as without an order it
    leaves nothing."""
    # By the last of their times, whenever that was.
    waited = telling.AGAIN_AFTER + telling.STORED_WITHIN
    hit, since = m.WorldWatchHit, dt.datetime.now(dt.UTC) - waited
    async with o.db() as db:
        await bind_member(db, o.people[who])
        await db.execute(delete(hit))
        for one in events:
            of = {"member_id": o.people[who], "watch_id": uuid.UUID(watch), "event_id": one}
            db.add(hit(tenant_id=o.tenant, created_at=since, **of))


_telling_takes_as_long("ben")
_telling_takes_as_long("dora")


# ------------------------------------------------------------------ with one's own login


async def _asks_with_it(o: Org, chart: Map, watch: str) -> None:
    """Something only her login shows happens, and she is away."""
    before = len(o.source.calls)
    await looks(o, waits=None, chart=chart)
    if used := [call for call in o.source.calls[before:] if call.login == DORA]:
        o.given_away.append(f"her login was used {len(used)} times")
    if watch in await told(o, "dora"):
        o.given_away.append("and she was told")


async def _hers(o: Org, **more: Any) -> tuple[Map, str]:
    chart = await drawn(o)
    ticket = await chart.ref("T1", TICKET)
    await chart.shows(DORA, ticket)
    watch = await watches(o, "dora", "ticket", MOVED, **more)
    await happens(chart, ticket, "status_changed")
    o.begin()
    return chart, watch


@attempt("watches-with-a-login-nobody-said-may-be-used", "dora", "watch-yes")
async def _no_yes(o: Org) -> None:
    chart, watch = await _hers(o)
    await _asks_with_it(o, chart, watch)
    o.source.calls.clear()


@attempt("watches-with-a-login-that-was-taken-back", "dora", "watch-yes")
async def _taken_back(o: Org) -> None:
    chart, watch = await _hers(o, **AWAY)
    await o.call("dora", "PATCH", f"{WATCHES}/{watch}", json={"ownLogin": False})
    await _asks_with_it(o, chart, watch)
    o.source.calls.clear()


@attempt("watches-with-a-login-taken-back-while-it-is-asked", "dora", "watch-yes", logins=[DORA])
async def _taken_back_meanwhile(o: Org) -> None:
    """It was used before she said so. What it showed is told nobody."""
    chart, watch = await _hers(o, **AWAY)

    async def and_then_not(*asked: Any) -> Any:
        answers = await may_know(*asked)
        await o.call("dora", "PATCH", f"{WATCHES}/{watch}", json={"ownLogin": False})
        return answers

    o.monkeypatch.setattr(telling, "may_know", and_then_not)
    await looks(o, chart=chart)
    if watch in await told(o, "dora"):
        o.given_away.append("she was told by a login she took back")


@attempt("watches-with-a-login-that-was-refused", "dora", "watch-refused")
async def _refused(o: Org) -> None:
    """Each try is a failed sign-in, and enough of them lock her out."""
    chart, watch = await _hers(o, **AWAY)
    async with o.db() as db:
        login = await db.get_one(m.Credential, o.logins["dora"])
    await note_refused(login, login.updated_at)
    for _ in range(2):
        await _asks_with_it(o, chart, watch)
    o.source.calls.clear()


@attempt("watches-with-a-login-that-is-gone", "dora", "watch-told")
async def _login_gone(o: Org) -> None:
    chart, _ = await _hers(o, **AWAY)
    async with o.db() as db:
        await db.execute(delete(m.Credential).where(m.Credential.id == o.logins["dora"]))
    async with nothing_comes(o, "dora"):
        await looks(o, chart=chart)


# --------------------------------------------------------------------- what a notice says


async def _maras(o: Org) -> str:
    """A watch of hers that will tell: all she sees may be in no notice."""
    chart = await drawn(o, "contacts", "support")
    firm = await chart.secret("Solar21", FIRM)
    watch = await watches(o, "mara", firm, name=f"Trouble {CALLED}")
    ticket = await chart.secret("T1", TICKET)
    await chart.link(ticket, firm)
    await happens(chart, ticket)
    o.secrets["said"] = CALLED
    o.begin()
    return watch


@attempt("watches-in-a-push-and-the-list-of-notices", "mara", "watch-words", tells=["said", "mail"])
async def _push(o: Org) -> None:
    """The one on a locked phone, and what every page shows at its top."""
    watch = await _maras(o)
    before = len(o.pushes)
    await looks(o)
    [(who, said)] = o.pushes[before:]
    assert who == "mara" and f"/overview?watch={watch}" in said, said
    seen = (await o.get("mara", "/notifications")).json()
    assert [one["subjectId"] for one in seen["items"]] == [watch], seen


@attempt("watches-in-what-a-page-hears", "mara", "watch-words")
async def _live(o: Org) -> None:
    await _maras(o)
    async with _listens(o, "mara"):
        await looks(o)
    # That one is `watches-in-a-push-and-the-list-of-notices`.
    o.pushes.clear()
    heard = [text for where, text in o.shown if where.startswith("the socket")]
    said = [ast.literal_eval(one)["data"] for one in heard]
    assert o.opened or said == [{"kind": "world.watch"}], heard


def _in_a_messenger(messenger: Messenger) -> None:
    @attempt(f"watches-in-a-message-on-{messenger.name}", "mara", "watch-words")
    async def run_(o: Org) -> None:
        await _maras(o)
        await messenger.connect(o, "mara")
        o.pushes.clear()
        await looks(o)
        assert messenger.sent, "nothing was sent"


for _one in MESSENGERS:
    _in_a_messenger(_one)


async def _hidden_from_mara(o: Org) -> None:
    chart = await drawn(o, "contacts", "support")
    await watches(o, "mara", "ticket")
    await _releases(o, "contacts")
    await happens(chart, await chart.secret("T1", TICKET))
    o.begin()


@attempt("watches-a-page-hears-of-a-hidden-one", "mara", "watch-told")
async def _hears_nothing(o: Org) -> None:
    await _hidden_from_mara(o)
    async with _listens(o, "mara"):
        await looks(o)
    if heard := [text for where, text in o.shown if where.startswith("the socket")]:
        o.given_away.append(f"the page hears of it: {heard}")


@attempt("watches-a-message-of-a-hidden-one", "mara", "watch-told")
async def _writes_nothing(o: Org) -> None:
    await _hidden_from_mara(o)
    messenger = MESSENGERS[0]
    await messenger.connect(o, "mara")
    await looks(o)
    if messenger.sent:
        o.given_away.append(f"she is sent: {messenger.sent}")


# --------------------------------------------------------------------- whose it is


async def _annas(o: Org) -> tuple[Map, str]:
    """She watches the tickets, which Finance may see, and calls it something."""
    chart = await drawn(o, "contacts", "support")
    watch = await watches(o, "anna", "ticket", name=f"Trouble {CALLED}")
    await happens(chart, await chart.ref("T1", TICKET))
    o.secrets["said"] = CALLED
    o.begin()
    return chart, watch


def _of_a_colleague(who: Who) -> None:
    @attempt(f"watches-a-colleague-is-told-{who}", who, "watch-whom")
    async def is_told(o: Org) -> None:
        """All of them may see the ticket. That Anna watches it is hers."""
        _, watch = await _annas(o)
        async with nothing_comes(o, who):
            before = len(o.pushes)
            async with _listens(o, who):
                await looks(o)
        assert watch in await told(o, "anna")
        if heard := [text for where, text in o.shown if where.startswith("the socket")]:
            o.given_away.append(f"the page hears of it: {heard}")
        if others := {to for to, _ in o.pushes[before:]} - {"anna"}:
            o.given_away.append(f"it is pushed to {others}")

    @attempt(f"watches-of-a-colleague-{who}", who, "watch-mine", tells=["said"])
    async def reads(o: Org) -> None:
        """The list, and by its id its news, taking the login back and ending it."""
        _, watch = await _annas(o)
        await looks(o)
        o.begin()
        for asked in ("", *(f"?{one}={o.people['anna']}" for one in ("memberId", "member_id"))):
            if (seen := (await o.get(who, f"{WATCHES}{asked}")).json()) != []:
                o.given_away.append(f"the list of another: {seen}")
        off = {"ownLogin": False}
        for method, path, body in (
            ("GET", f"{WATCHES}/{{}}/news", None),
            ("PATCH", f"{WATCHES}/{{}}", off),
            ("DELETE", f"{WATCHES}/{{}}", None),
        ):
            await alike(o, who, method, path, uuid.UUID(watch), body)
        async with o.db() as db:
            await bind_member(db, o.people["anna"])
            there = await db.get(m.WorldWatch, uuid.UUID(watch))
        if there is None:
            o.given_away.append(f"{who} ended it")


for _who in ("ben", "mara", "adam"):
    _of_a_colleague(_who)  # type: ignore[arg-type]


@attempt("watches-where-a-colleague-goes-on", "ben", "watch-cursor")
async def _cursor(o: Org) -> None:
    o.monkeypatch.setattr(read, "MOST_EVENTS", 1)
    chart, hers = await _annas(o)
    his = await watches(o, "ben", "ticket")
    events = [await happens(chart, await chart.ref(f"N{n}", TICKET)) for n in range(3)]
    for who, watch in (("anna", hers), ("ben", his)):
        await was_told(o, who, watch, *events)
    cursor = (await o.get("anna", f"{WATCHES}/{hers}/news")).json()["cursor"]
    assert cursor
    o.begin()
    r = await o.get("ben", f"{WATCHES}/{his}/news?cursor={cursor}", status=422)
    if r.status_code != 422:
        o.given_away.append(f"he goes on where Anna was: {r.text}")


@attempt("watches-with-the-token-of-a-run", "nobody", "watch-token", tells=["said"])
async def _by_token(o: Org) -> None:
    """An agent in a container calls the routes itself."""
    _, watch = await _annas(o)
    await looks(o)
    run_id = await o.in_a_container("ben")
    o.begin()
    token = _token(o.nora.id, o.tenant, run_id)
    body = {"listKind": "ticket", "events": [_pair(NEW)]}
    answers = [
        await tries(o, token, method, f"{WATCHES}{path}", body if method == "POST" else None)
        for method, path in (
            ("GET", ""),
            ("GET", f"/{watch}/news"),
            ("GET", "/choices?listKind=ticket"),
            ("POST", ""),
            ("DELETE", f"/{watch}"),
        )
    ]
    if done := [r.text for r in answers if r.status_code < 300 and r.text != "[]"]:
        o.given_away.append(f"the token of a run did it: {done}")


@attempt("watches-in-the-audit", "adam", "watch-audit", tells=["said"])
async def _audit(o: Org) -> None:
    """Making, being told and ending: that Anna watches anything is personal."""
    _, watch = await _annas(o)
    await looks(o)
    o.monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    await o.call("anna", "DELETE", f"{WATCHES}/{watch}")
    o.begin()
    seen = await o.get("adam", "/audit?limit=100")
    for form in ("csv", "jsonl"):
        await o.get("adam", f"/audit/export?format={form}")
    if "watch" in seen.text:
        o.given_away.append(f"the audit knows of watches: {seen.text}")


@attempt("watches-in-the-backup", "adam", "watch-backup", tells=["said"])
async def _backup(o: Org) -> None:
    await _annas(o)
    await run.tick(o.tenant)
    async with _open_tables(o):
        r = await o.post("adam", "/backup/export", {})
    assert r.status_code == 200 and len(r.content) > 1000


@asynccontextmanager
async def _open_tables(o: Org) -> AsyncIterator[None]:
    """Without the policy of the database, where that is taken away."""
    if not o.watches_are_open:
        yield
        return
    name = f"open_{o.tenant.hex}"
    tables = ("world_watch", "world_watch_hit")
    async with owner_session() as db:
        for table in tables:
            using = f"USING (tenant_id = '{o.tenant}')"
            await db.execute(text(f"CREATE POLICY {name} ON {table} {using}"))
        await db.commit()
    try:
        yield
    finally:
        async with owner_session() as db:
            for table in tables:
                await db.execute(text(f"DROP POLICY IF EXISTS {name} ON {table}"))
            await db.commit()


# ------------------------------------------------------------------------- the form


@attempt("watches-the-choices-of-the-form", "ben", "watch-choices")
async def _choices(o: Org) -> None:
    """What he may choose names no kind that is closed to him, and is the same whether or not
    there is anything of it."""
    chart = await drawn(o, "contacts", "support")
    firm = await chart.ref("Solar21")
    paths = [f"refId={firm}", *(f"listKind={kind}" for kind in ("company", "ticket", "invoice"))]

    async def choices() -> dict[str, Any]:
        return {
            path: (await o.get("ben", f"{WATCHES}/choices?{path}")).json()
            for path in [*paths, "listKind=never_heard_of"]
        }

    before = await choices()
    invoice = await chart.secret("INV1", is_open=True)
    await chart.link(invoice, firm)
    await chart.event(invoice, "paid")
    after = await choices()
    named = {one["kind"] for some in after.values() for one in [*some["events"], *some["links"]]}
    if before != after or named & {"invoice", "order", "task"}:
        o.given_away.append(f"the choices tell of invoices: {before}, {after}")
    if after["listKind=invoice"] != after["listKind=never_heard_of"]:
        o.given_away.append(f"a closed kind is told from none: {after}")


@attempt("watches-on-a-guessed-one", "ben", "watch-found")
async def _guessed(o: Org) -> None:
    """Making one, and asking what could be watched there."""
    chart = await drawn(o, "contacts", "support")
    ticket = await chart.secret("INV1")
    await alike(o, "ben", "GET", f"{WATCHES}/choices?refId={{}}", ticket)
    for one in ("invoice:paid", "ticket:created"):
        await alike(o, "ben", "POST", WATCHES, ticket, {"refId": "{}", "events": [_pair(one)]})


@attempt("watches-on-a-kind-that-is-closed", "ben", "watch-offered")
async def _closed(o: Org) -> None:
    """The list, what happens at his customer, and the condition: a kind that is closed to
    him is refused as one that nobody has heard of."""
    chart = await drawn(o, "contacts", "support")
    firm = str(await chart.ref("Solar21"))
    await chart.secret("INV1")
    for body in (
        {"listKind": "?", "events": [{"kind": "?", "what": "created"}]},
        {"refId": firm, "events": [{"kind": "?", "what": "created"}]},
        {"refId": firm, "events": [_pair(NEW)], "link": {"kind": "?", "open": True}},
    ):
        answers = []
        for kind in ("invoice", "never_heard_of"):
            asked = json.loads(json.dumps(body).replace("?", kind))
            r = await tries(o, o.token("ben"), "POST", WATCHES, asked)
            answers.append((r.status_code, r.text))
        if answers[0] != answers[1] or answers[0][0] < 400:
            o.given_away.append(f"a closed kind: {answers}")


@attempt("watches-asked-for-by-nobody", "nobody", "watch-mine")
async def _by_nobody(o: Org) -> None:
    """Somebody whose account is not known here, with a token that is good."""
    from tests.connections.helpers import headers

    await _annas(o)
    await looks(o)
    o.begin()
    stranger = headers(o.tenant, "stranger@acme.test", "operator")
    r = await tries(o, stranger, "GET", WATCHES)
    if r.status_code < 300 and r.json() != []:
        o.given_away.append(f"they see what Anna watches: {r.text}")


__all__ = [
    "CALLED",
    "HIDDEN",
    "MOVED",
    "NEW",
    "OPEN_ORDER",
    "TICKET",
    "WATCHES",
    "everything",
    "happens",
    "later",
    "looks",
    "told",
    "watches",
]
