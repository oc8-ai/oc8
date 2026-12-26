"""What the pages of the map ask for: lists page by page, and what a record is called.
Nothing of it, neither order, cursor nor "more", tells of a record that is hidden."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.world import read
from oc8.world.paging import Place, sealed, unsealed
from tests.world.chart import NOW, Chart, ago
from tests.world.test_read import _call, _hide, statements

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

ANNA = "anna@acme.test"


async def _get(chart: Chart, path: str, who: str = ANNA, **params: Any) -> dict[str, Any]:
    got = await _call(chart, "GET", path, who, params=params)
    assert got.status_code == 200, got.text
    answer: dict[str, Any] = got.json()
    return answer


async def _pages(
    chart: Chart, path: str, holds: str, first: str | None = None, **params: Any
) -> list[dict[str, Any]]:
    """The answers one after another, as somebody reads on to the end."""
    pages: list[dict[str, Any]] = []
    cursor = first
    while True:
        asked = params if cursor is None else {**params, "cursor": cursor}
        pages.append(await _get(chart, path, **asked))
        cursor = pages[-1]["cursor"]
        if cursor is None:
            return pages
        assert pages[-1][holds] and len(pages) < 50


def _names(pages: list[dict[str, Any]], holds: str) -> list[str]:
    return [one["record"]["name"] for page in pages for one in page[holds]]


async def _organisations_login(chart: Chart) -> None:
    source = chart.sources["odoo"]
    await chart.acme.change(m.WorldSource, source, credential_id=chart.acme.login)


# ------------------------------------------------------------------------- a record


async def test_a_record_has_words_and_a_link(chart: Chart) -> None:
    await _organisations_login(chart)
    firm = await chart.ref("Solar21")
    facts = {
        "amount_untaxed": None,
        "amount_total": 4711.5,
        "currency_id": "EUR",
        "date_order": "2026-12-01 10:30:00",
        "not_declared": "x",
    }
    order = await chart.ref("S1", "sale.order", record_id="7", status="sale", facts=facts)
    await chart.link(order, firm)
    await chart.person("anna", "contacts", "sales")
    thing = await _get(chart, f"/things/{order}")
    [record] = thing["records"]
    assert record["record"] == "7"
    assert record["url"] == "https://odoo.acme.test/web#id=7&model=sale.order&view_type=form"
    assert (record["status"], record["statusLabel"]) == ("sale", "Sales order")
    assert record["statusLabelTranslations"] == {"de": "Auftrag"}
    plain = {"valueLabel": None, "valueLabelTranslations": {}, "currency": None}
    assert record["facts"] == [
        {
            **plain,
            "key": "amount_total",
            "label": "Total",
            "labelTranslations": {"de": "Gesamtbetrag"},
            "type": "money",
            "value": 4711.5,
            "currency": "EUR",
        },
        {
            **plain,
            "key": "date_order",
            "label": "Order date",
            "labelTranslations": {"de": "Auftragsdatum"},
            "type": "date",
            "value": "2026-12-01T10:30:00+00:00",
        },
        # Without a word of the capa it is called what the system calls it.
        {
            **plain,
            "key": "not_declared",
            "label": "not_declared",
            "labelTranslations": {},
            "type": "text",
            "value": "x",
        },
    ]
    # And so has every other one that is named.
    [link] = (await _get(chart, f"/things/{firm}"))["links"]
    assert link["record"].items() <= record.items()


async def test_a_state_is_called_by_its_name(chart: Chart) -> None:
    """A stage is a text of the system already; a value nobody has a word for is shown."""
    paid = await chart.ref(
        "INV1", "account.move", status="posted", facts={"payment_state": "not_paid"}
    )
    task = await chart.ref("T1", "project.task", status="In review", facts={"state": "new one"})
    await chart.person("anna", "accounting", "projects")
    [invoice] = (await _get(chart, f"/things/{paid}"))["records"]
    [fact] = invoice["facts"]
    assert (fact["value"], fact["valueLabel"]) == ("not_paid", "Not paid")
    assert fact["valueLabelTranslations"] == {"de": "Nicht bezahlt"}
    [record] = (await _get(chart, f"/things/{task}"))["records"]
    assert (record["statusLabel"], record["statusLabelTranslations"]) == ("In review", {})
    assert [(one["value"], one["valueLabel"]) for one in record["facts"]] == [("new one", None)]


async def test_a_value_of_another_type_is_shown_as_text(chart: Chart) -> None:
    facts = {"amount_total": "a lot", "date_order": "soon"}
    order = await chart.ref("S1", "sale.order", facts=facts)
    await chart.person("anna", "sales")
    [record] = (await _get(chart, f"/things/{order}"))["records"]
    assert [(one["type"], one["value"], one["currency"]) for one in record["facts"]] == [
        ("text", "a lot", None),
        ("text", "soon", None),
    ]


async def test_what_the_login_may_not_read_is_in_no_word(chart: Chart) -> None:
    facts = {"amount_total": 4711, "currency_id": "EUR"}
    order = await chart.ref("S1", "sale.order", status="sale", facts=facts)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    chart.bridge.unknown_fields = {"amount_total"}
    [record] = (await _get(chart, f"/things/{order}"))["records"]
    assert (record["name"], record["statusLabel"], record["facts"]) == ("S1", None, [])


async def test_links_cost_the_same_however_many_records_there_are(chart: Chart) -> None:
    await _organisations_login(chart)
    anna = await chart.person("anna", "sales")
    sent = []
    for many in (1, 12):
        for n in range(many):
            await chart.ref(f"S{many} {n}", "sale.order")
        async with chart.asks(anna) as (db, sight):
            with statements() as made:
                found = await read.things(db, sight, "order")
        assert all(hit.record.url for hit in found.hits)
        sent.append(len(made))
    assert sent[0] == sent[1]


# -------------------------------------------------------------------- the list of a kind


async def test_a_list_is_read_page_by_page_the_last_changed_first(chart: Chart) -> None:
    same = ago(hours=5)
    for n in range(7):
        # Some at the very same time: these are in one order too, and none twice.
        at = same if n in (2, 3, 4) else ago(hours=n if n < 2 else n + 3)
        await chart.ref(f"S{n}", "sale.order", changed_there=at)
    await chart.ref("Solar21")
    await chart.person("anna", "contacts", "sales")
    pages = await _pages(chart, "/things", "hits", kind="order", limit=2)
    names = _names(pages, "hits")
    assert [len(page["hits"]) for page in pages] == [2, 2, 2, 1]
    assert sorted(names) == [f"S{n}" for n in range(7)]
    assert names[:2] == ["S0", "S1"] and names[5:] == ["S5", "S6"]
    assert [page["more"] for page in pages] == [True, True, True, False]
    assert pages[0].keys() == {"hits", "cursor", "more", "silent", "byOwnLogin"}
    # A page is fifty, unless fewer are asked for.
    assert read.MOST_LISTED == 50
    refused = await _call(chart, "GET", "/things", ANNA, params={"kind": "order", "limit": 51})
    assert refused.status_code == 422


async def test_a_list_has_only_open_or_only_closed_ones(chart: Chart) -> None:
    for name, is_open in (("open", True), ("closed", False), ("neither", None)):
        await chart.ref(name, "sale.order", is_open=is_open)
    await chart.person("anna", "sales")
    for asked, names in (
        ({}, {"open", "closed", "neither"}),
        ({"open": "true"}, {"open"}),
        ({"open": "false"}, {"closed"}),
    ):
        found = await _get(chart, "/things", kind="order", **asked)
        assert {hit["record"]["name"] for hit in found["hits"]} == names


async def test_a_thing_is_in_a_list_once_where_it_changed_last(chart: Chart) -> None:
    """Also when its records are far apart, on two pages."""
    await chart.on("desk")
    new = await chart.ref("Solar21", changed_there=ago(hours=1))
    for n in range(4):
        await chart.ref(f"Firm {n}", changed_there=ago(hours=2 + n))
    old = await chart.ref("Solar 21", system="desk", changed_there=ago(hours=9))
    await chart.join(new, old)
    await chart.person("anna", "contacts", desk=True)
    pages = await _pages(chart, "/things", "hits", kind="company", limit=2)
    assert _names(pages, "hits") == ["Solar21", "Firm 0", "Firm 1", "Firm 2", "Firm 3"]
    assert pages[0]["hits"][0]["systems"] == ["desk", "odoo"]
    # Who may see the old one alone has it at its own place.
    await chart.person("ben", desk=True)
    [hit] = (await _get(chart, "/things", "ben@acme.test", kind="company"))["hits"]
    assert (hit["record"]["name"], hit["systems"]) == ("Solar 21", ["desk"])


@pytest.mark.parametrize("own_login", [False, True])
async def test_an_open_record_stands_for_its_thing_beside_a_closed_one(
    chart: Chart, own_login: bool
) -> None:
    await chart.on("desk")
    closed = await chart.ref("Solar21", is_open=False, changed_there=ago(hours=1))
    opened = await chart.ref("Solar 21", system="desk", is_open=True)
    await chart.join(closed, opened)
    anna = await chart.person("anna", *(() if own_login else ("contacts",)), desk=True)
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(closed)
    found = await _get(chart, "/things", kind="company", open="true")
    assert _names([found], "hits") == ["Solar 21"]


@pytest.mark.parametrize("own_login", [False, True])
async def test_hidden_records_change_no_page(chart: Chart, own_login: bool) -> None:
    """Among the visible ones, before and after them, at the same time and joined to
    them: every page, its cursor and the calls it takes are as without them."""
    await chart.on("desk")
    orders = [
        await chart.ref(f"S{n}", "sale.order", changed_there=ago(hours=2 * n + 2), is_open=True)
        for n in range(7)
    ]
    firms = [await chart.ref(f"Firm {n}", changed_there=ago(hours=2 * n + 2)) for n in range(4)]
    for n, firm in enumerate(firms):
        await chart.key(firm, "vat", f"DE{n}")
    for order in orders:
        await chart.link(order, firms[0])
        await chart.event(order, "created", ago(hours=3))
    anna = await chart.person("anna", *(() if own_login else ("contacts", "sales")))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(*orders, *firms)

    async def told() -> list[Any]:
        found: list[Any] = []
        for path, holds, asked in (
            ("/things", "hits", {"kind": "order", "limit": 2}),
            ("/things", "hits", {"kind": "order", "limit": 2, "open": "true"}),
            ("/things", "hits", {"kind": "company", "limit": 3}),
            (f"/things/{firms[0]}/links", "links", {"kind": "order"}),
            (f"/things/{firms[0]}/history", "lines", {}),
        ):
            await chart.forget()
            chart.bridge.calls.clear()
            pages = await _pages(chart, path, holds, **asked)
            found.append((path, pages, chart.bridge.sent()))
        return found

    before = await told()
    assert [len(pages) for _, pages, _ in before] == [4, 4, 2, 1, 1]
    for n in range(8):
        for system, entity in (("odoo", "sale.order"), ("desk", "res.partner")):
            for hours in (2 * n + 1, 2 * n + 2):
                fields = {"changed_there": ago(hours=hours), "is_open": True}
                entry = chart.entry("elsewhere", system)
                hidden = await chart.ref("Hidden", entity, system=system, entry=entry, **fields)
                await chart.link(hidden, firms[0])
                await chart.event(hidden, "paid", ago(hours=3))
                if entity == "res.partner":
                    await chart.key(hidden, "vat", f"DE{n % 4}")
    await chart.rejoin()
    if own_login:
        await _hide(chart, 0, 150)
    after = await told()
    for one, other in zip(before, after, strict=True):
        assert one == other


async def test_a_private_person_only_a_hidden_record_names_moves_no_page(chart: Chart) -> None:
    for n in range(5):
        await chart.ref(f"P{n}", kind="person", changed_there=ago(hours=2 * n + 2))
    await chart.person("anna", "contacts")
    before = await _pages(chart, "/things", "hits", kind="person", limit=2)
    for n in range(5):
        private = await chart.ref(
            "Eva", kind="person", only_when_named=True, changed_there=ago(hours=2 * n + 1)
        )
        await chart.link(await chart.ref("S1", "sale.order"), private)
    assert await _pages(chart, "/things", "hits", kind="person", limit=2) == before
    # Who sees the orders sees them.
    await chart.person("ben", "contacts", "sales")
    found = await _get(chart, "/things", "ben@acme.test", kind="person")
    assert len(found["hits"]) == 10


async def test_a_login_of_ones_own_lists_what_its_system_says(chart: Chart) -> None:
    """The last changed page of the kind, and where there is more it is said."""
    orders = [
        await chart.ref(f"S{n:03}", "sale.order", changed_there=ago(minutes=n)) for n in range(103)
    ]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*orders[:4], *orders[5:])
    pages = await _pages(chart, "/things", "hits", kind="order")
    names = _names(pages, "hits")
    assert names == [f"S{n:03}" for n in range(101) if n != 4]
    # Nothing follows, and it is no end all the same.
    assert (pages[-1]["cursor"], pages[-1]["more"]) == (None, True)
    assert all(page["byOwnLogin"] for page in pages)
    # Asked for the kind that is meant, and the same on every page.
    asked = [c.arguments["model"] for c in chart.bridge.calls if "1970" in str(c.arguments)]
    assert asked == ["sale.order"] * len(pages)


async def test_other_kinds_of_one_table_take_no_place_from_a_kind(chart: Chart) -> None:
    """People and addresses are kept with the companies, and there are many more of them."""
    firms = [await chart.ref(f"Firm {n}", changed_there=ago(days=9)) for n in range(3)]
    others = [await chart.ref(f"P{n}", kind="address") for n in range(120)]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*firms, *others)
    found = await _get(chart, "/things", kind="company")
    assert ({hit["record"]["name"] for hit in found["hits"]}, found["more"]) == (
        {"Firm 0", "Firm 1", "Firm 2"},
        False,
    )


async def test_a_silent_system_is_named_in_a_list(chart: Chart) -> None:
    await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    chart.bridge.fails = RuntimeError("away")
    found = await _get(chart, "/things", kind="order")
    assert (found["hits"], found["silent"]) == ([], ["odoo"])


# ----------------------------------------------------------- the rest of a thing


async def _customer(chart: Chart, many: int) -> uuid.UUID:
    firm = await chart.ref("Solar21")
    for n in range(many):
        fields = {"is_open": n % 3 == 0, "changed_there": ago(hours=n // 2)}
        order = await chart.ref(f"S{n:02}", "sale.order", **fields)
        await chart.link(order, firm)
    return firm


@pytest.mark.parametrize("own_login", [False, True])
async def test_the_links_go_on_where_the_thing_stops(chart: Chart, own_login: bool) -> None:
    firm = await _customer(chart, 47)
    bill = await chart.ref("INV1", "account.move")
    await chart.link(bill, firm)
    anna = await chart.person("anna", *(() if own_login else ("contacts", "sales", "accounting")))
    if own_login:
        await chart.acme.credential(owner=anna)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            from sqlalchemy import select

            everything = list(await db.scalars(select(m.WorldRef.id)))
        await chart.opens(*everything)
    thing = await _get(chart, f"/things/{firm}")
    assert thing["moreOf"] == ["order"] and thing["linkCursors"].keys() == {"order"}
    pages = await _pages(
        chart, f"/things/{firm}/links", "links", thing["linkCursors"]["order"], kind="order"
    )
    first = [link["record"] for link in thing["links"] if link["record"]["kind"] == "order"]
    rest = [link["record"] for page in pages for link in page["links"]]
    assert [len(page["links"]) for page in pages] == [20, 7] and len(first) == 20
    assert len({one["refId"] for one in first + rest}) == 47
    # Open ones first, and of these the last changed.
    order = [(not one["isOpen"], one["changedAt"]) for one in first + rest]
    assert [is_closed for is_closed, _ in order] == sorted(is_closed for is_closed, _ in order)
    for side in (False, True):
        times = [at for is_closed, at in order if is_closed is side]
        assert times == sorted(times, reverse=True)
    # Without a cursor they begin where the thing does.
    again = await _get(chart, f"/things/{firm}/links", kind="order")
    assert [link["record"] for link in again["links"]] == first


async def test_a_record_linked_in_many_ways_is_on_one_page(chart: Chart) -> None:
    """And read by two connections: it is one line, wherever a page ends."""
    await chart.on("desk")
    await chart.on("twin", of="desk")
    firm = await chart.ref("Solar21", system="desk")
    for n in range(45):
        for system, minutes in (("desk", 0), ("twin", 47 * n)):
            order = await chart.ref(
                f"S{n:02}",
                "sale.order",
                system=system,
                record_id=str(1000 + n),
                changed_there=ago(hours=n, minutes=minutes),
            )
            for kind in ("belongs_to", "concerns"):
                await chart.link(order, firm, kind)
    team = await chart.acme.team("Both")
    for name in ("desk", "twin"):
        await chart.acme.release(team, name, {"all"})
    await chart.acme.person(ANNA, team)
    pages = await _pages(chart, f"/things/{firm}/links", "links", kind="order")
    assert _names(pages, "links") == [f"S{n:02}" for n in range(45)]


async def test_the_history_goes_on_where_the_thing_stops(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    for n in range(120):
        params = {"field": "n", "to": n}
        # Three at a time.
        await chart.event(order, "value_changed", ago(minutes=n // 3), params=params)
    await chart.person("anna", "contacts", "sales")
    thing = await _get(chart, f"/things/{firm}")
    assert thing["moreHistory"] and len(thing["history"]) == 50
    cursor = thing["historyCursor"]
    pages = await _pages(chart, f"/things/{firm}/history", "lines", cursor)
    assert [len(page["lines"]) for page in pages] == [50, 20]
    lines = thing["history"] + [line for page in pages for line in page["lines"]]
    assert sorted(line["new"] for line in lines) == list(range(120))
    assert [line["at"] for line in lines] == sorted((li["at"] for li in lines), reverse=True)


async def test_a_change_two_connections_read_is_told_on_one_page(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(read, "MOST_EVENTS", 3)
    await chart.on("desk")
    await chart.on("twin", of="desk")
    ids = [await chart.ref("S1", "sale.order", system=s, record_id="7") for s in ("desk", "twin")]
    for n in range(10):
        for ref in ids:
            params = {"to": n}
            at = ago(hours=n // 2)
            await chart.event(ref, "status_changed", at, origin=f"at {n}", params=params)
    team = await chart.acme.team("Both")
    for name in ("desk", "twin"):
        await chart.acme.release(team, name, {"all"})
    await chart.acme.person(ANNA, team)
    pages = await _pages(chart, f"/things/{ids[0]}/history", "lines")
    assert sorted(line["new"] for page in pages for line in page["lines"]) == list(range(10))


async def test_the_rest_of_a_hidden_thing_is_the_rest_of_none(chart: Chart) -> None:
    hidden = await chart.ref("S1", "sale.order")
    await chart.person("anna", "contacts")
    for path, asked in (("links", {"kind": "order"}), ("history", {})):
        told = []
        for ref in (hidden, uuid.uuid4()):
            with statements() as made:
                got = await _call(chart, "GET", f"/things/{ref}/{path}", ANNA, params=asked)
            told.append((got.status_code, got.json(), made))
        assert told[0] == told[1]
        assert told[0][:2] == (404, {"detail": {"code": "nothing_to_see"}})


async def test_a_change_is_told_in_words(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    plan = await chart.ref("T1", "project.task")
    changed = {"field": "state", "from": "draft", "to": "sale"}
    await chart.event(order, "status_changed", ago(hours=1), params=changed)
    unnamed = {"field": "not_declared", "from": 1, "to": 2}
    await chart.event(order, "value_changed", ago(hours=2), params=unnamed)
    await chart.event(order, "created", ago(hours=3))
    moved = {"field": "stage_id", "from": None, "to": "In review"}
    await chart.event(plan, "status_changed", ago(hours=1), params=moved)
    await chart.person("anna", "sales", "projects")
    names = ("field", "fieldLabel", "old", "oldLabel", "new", "newLabel")
    state, other, created = (await _get(chart, f"/things/{order}"))["history"]
    assert [state[name] for name in names] == [
        *("state", "Status", "draft", "Quotation", "sale", "Sales order")
    ]
    assert state["fieldLabelTranslations"] == {"de": "Status"}
    assert state["oldLabelTranslations"] == {"de": "Angebot"}
    assert state["newLabelTranslations"] == {"de": "Auftrag"}
    # Nobody has a word for it: it stays as the system has it.
    assert [other[name] for name in names] == ["not_declared", "not_declared", 1, None, 2, None]
    assert [created[name] for name in names] == [None] * 6
    [stage] = (await _get(chart, f"/things/{plan}/history"))["lines"]
    assert (stage["fieldLabel"], stage["new"], stage["newLabel"]) == ("Stage", "In review", None)
    # Wherever a line is told.
    since = ago(days=2).isoformat()
    lines = (await _get(chart, "/changes", since=since, kinds="order"))["lines"]
    assert lines[0] == state


# ----------------------------------------------------------------------- the cursor


async def test_a_cursor_says_nothing_and_opens_nothing(chart: Chart) -> None:
    orders = [
        await chart.ref(f"S{n}", "sale.order", changed_there=ago(hours=n + 1)) for n in range(4)
    ]
    firm = await chart.ref("Solar21")
    await chart.person("anna", "sales", "contacts")
    await chart.person("ben", "sales", "contacts")
    asked = {"kind": "order", "limit": 2}
    cursor = (await _get(chart, "/things", **asked))["cursor"]
    raw = base64.urlsafe_b64decode(cursor + "==")
    for ref in orders:
        assert ref.bytes not in raw and str(ref) not in cursor
    changed = ("A" if cursor[5] != "A" else "B").join((cursor[:5], cursor[6:]))
    for params, who in (
        ({**asked, "cursor": changed}, ANNA),
        ({**asked, "cursor": cursor[:-3]}, ANNA),
        ({**asked, "cursor": "ä"}, ANNA),
        ({**asked, "cursor": ""}, ANNA),
        # Of another list, and of another person.
        ({**asked, "kind": "invoice", "cursor": cursor}, ANNA),
        ({**asked, "open": "true", "cursor": cursor}, ANNA),
        ({**asked, "cursor": cursor}, "ben@acme.test"),
    ):
        got = await _call(chart, "GET", "/things", who, params=params)
        assert (got.status_code, got.json()) == (422, {"detail": {"code": "bad_cursor"}}), params
    got = await _call(
        chart, "GET", f"/things/{firm}/links", ANNA, params={"kind": "order", "cursor": cursor}
    )
    assert got.status_code == 422
    # What was taken away meanwhile is gone from the next page.
    await chart.acme.change(m.WorldRef, orders[2], entry=chart.entry("elsewhere"))
    assert _names([await _get(chart, "/things", **asked, cursor=cursor)], "hits") == ["S3"]


async def test_a_cursor_is_as_long_for_every_place() -> None:
    question = ("things", uuid.uuid4())
    times = (NOW, dt.datetime(1, 1, 1, tzinfo=dt.UTC), dt.datetime(9999, 1, 1, tzinfo=dt.UTC))
    places = [Place(at, uuid.uuid4(), is_open) for at in times for is_open in (True, False)]
    made = [sealed(place, question) for place in places]
    assert len({len(one) for one in made}) == 1
    assert [unsealed(one, question) for one in made] == places
    exact = Place(NOW + dt.timedelta(microseconds=1), uuid.uuid4())
    assert unsealed(sealed(exact, question), question) == exact
