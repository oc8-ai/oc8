"""What the pages of the map ask for: lists page by page, and what a record is called.
Nothing of it, neither order, cursor nor "more", tells of a record that is hidden."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select, update

from oc8 import models as m
from oc8.api.v1.world import Paged
from oc8.auth.principal import Principal
from oc8.auth.provider import get_identity_provider
from oc8.data_rights.touched import AREAS_KEY
from oc8.directory.read import DIRECTORY_SETTING
from oc8.world import read
from oc8.world.paging import Place, sealed, unsealed
from tests.connections.helpers import api
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import NOW, Chart, ago
from tests.world.test_read import _call, _hide, _many, statements
from tests.world.test_sight import REACH, _enable, _team_of

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

ANNA = "anna@acme.test"


async def _get(chart: Chart, path: str, who: str = ANNA, **params: Any) -> dict[str, Any]:
    got = await _call(chart, "GET", path, who, params=params)
    assert got.status_code == 200, got.text
    answer: dict[str, Any] = got.json()
    return answer


async def _pages(
    chart: Chart,
    path: str,
    holds: str,
    first: str | None = None,
    *,
    empty: bool = False,
    **params: Any,
) -> list[dict[str, Any]]:
    """The answers one after another, as somebody reads on to the end. `empty`: all that
    is left of a page may have been on earlier ones."""
    pages: list[dict[str, Any]] = []
    cursor = first
    while True:
        asked = params if cursor is None else {**params, "cursor": cursor}
        pages.append(await _get(chart, path, **asked))
        cursor = pages[-1]["cursor"]
        if cursor is None:
            return pages
        assert (empty or pages[-1][holds]) and len(pages) < 50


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
    # True is no number, and the currency of what is none is told all the same.
    await chart.acme.change(m.WorldRef, order, facts={"amount_total": True, "currency_id": "EUR"})
    [record] = (await _get(chart, f"/things/{order}"))["records"]
    assert [(one["type"], one["value"], one["currency"]) for one in record["facts"]] == [
        ("text", True, "EUR")
    ]


async def test_there_is_no_link_once_the_login_leads_elsewhere(chart: Chart) -> None:
    """The same number is another record there."""
    login = await chart.acme.credential()
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], credential_id=login)
    order = await chart.ref("S1", "sale.order")
    # Her department has another one, which goes on to lead there.
    team = await _team_of(chart, await chart.person("anna", "sales"))
    await _enable(chart, chart.acme.login, team)

    async def url() -> str | None:
        [record] = (await _get(chart, f"/things/{order}"))["records"]
        found: str | None = record["url"]
        return found

    before = await url()
    assert before is not None
    values = {"url": "https://odoo.acme.test", "database": "acme", "username": "reader"}
    for other in ({"database": "test"}, {"url": "https://other.acme.test"}):
        await chart.acme.change(m.Credential, login, field_values=values | other)
        assert await url() is None
    await chart.acme.change(m.Credential, login, field_values=values)
    assert await url() == before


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


async def _in_both(chart: Chart, many: int, odoo: float, desk: float) -> list[uuid.UUID]:
    """Firms that are in both systems, by their VAT id; those of "odoo". `odoo`, `desk`:
    hours ago the first changed there."""
    ids = []
    for system, hours in (("odoo", odoo), ("desk", desk)):
        for n in range(many):
            at = ago(hours=hours, minutes=n)
            firm = await chart.ref(f"Firm {n:02}", system=system, changed_there=at)
            await chart.key(firm, "vat", f"DE{n:03}")
            ids.append(firm)
    await chart.rejoin(*ids)
    return ids[:many]


@pytest.mark.parametrize(("odoo", "desk"), [(1, 120), (120, 1), (1, 1.5)])
@pytest.mark.parametrize("own_login", [False, True])
async def test_a_thing_of_ones_own_and_a_released_record_is_listed_once(
    chart: Chart, own_login: bool, odoo: float, desk: float
) -> None:
    """Also when there are more than the systems are asked about in one step."""
    await chart.on("desk")
    firms = await _in_both(chart, 60, odoo, desk)
    anna = await chart.person("anna", *(() if own_login else ("contacts",)), desk=True)
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(*firms)
    for limit in (7, 30, 50):
        asked = {"kind": "company", "limit": limit}
        pages = await _pages(chart, "/things", "hits", empty=True, **asked)
        hits = [(hit["record"]["name"], hit["systems"]) for page in pages for hit in page["hits"]]
        assert hits == [(f"Firm {n:02}", ["desk", "odoo"]) for n in range(60)]


async def test_ones_own_wait_where_the_page_of_the_released_ones_ends(chart: Chart) -> None:
    """Three connections read each of these: the first look ends before the page is full."""
    systems = ("desk", "twin", "third")
    for system in systems:
        await chart.on(system, of="desk")
    hers = []
    for n in range(10):
        for system in systems if n < 6 else ("odoo",):
            fields = {"record_id": str(1000 + n), "changed_there": ago(hours=n)}
            order = await chart.ref(f"S{n}", "sale.order", system=system, **fields)
            hers += [order] if system == "odoo" else []
    team = await chart.acme.team("All")
    for system in systems:
        await chart.acme.release(team, system, {"all"})
    await chart.acme.credential(owner=await chart.acme.person(ANNA, team))
    await chart.opens(*hers)
    pages = await _pages(chart, "/things", "hits", kind="order", limit=4)
    assert _names(pages, "hits") == [f"S{n}" for n in range(10)]


async def test_a_thing_is_listed_where_its_newer_record_is_not(chart: Chart) -> None:
    """It is hers too, but behind the last her system was asked for. That it is there is
    found by its key, whatever keys her others have."""
    await chart.on("desk")
    newer = await _many(chart, [f"N{n:03}" for n in range(101)], "res.partner")
    for n, one in enumerate(newer):
        await chart.key(one, "vat", f"AT{n:03}")
    old = await chart.ref("Solar21", changed_there=ago(days=2))
    there = await chart.ref("Solar 21", system="desk", changed_there=ago(days=3))
    for one in (old, there):
        await chart.key(one, "vat", "DE1")
    await chart.rejoin(old, there)
    anna = await chart.person("anna", desk=True)
    await chart.acme.credential(owner=anna)
    await chart.opens(*newer, old, there)
    pages = await _pages(chart, "/things", "hits", kind="company")
    last = pages[-1]["hits"][-1]
    assert (last["record"]["name"], last["systems"]) == ("Solar 21", ["desk", "odoo"])
    assert pages[-1]["more"]


async def test_people_are_not_crowded_out_by_addresses(chart: Chart) -> None:
    firm = await chart.ref("Firm")
    eva = await chart.ref("Eva", kind="person", changed_there=ago(days=9))
    others = [await chart.ref(f"P{n}", kind="address") for n in range(120)]
    for one in others:
        await chart.link(one, firm, "part_of")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(eva, firm, *others)
    found = await _get(chart, "/things", kind="person")
    assert (_names([found], "hits"), found["more"]) == (["Eva"], False)


async def test_the_open_ones_are_asked_for_in_the_system(chart: Chart) -> None:
    """Else older open orders behind a hundred closed ones would be in no list."""
    closed = await _many(chart, [f"C{n:03}" for n in range(110)], "sale.order")
    opened = [
        await chart.ref(f"O{n}", "sale.order", is_open=True, changed_there=ago(days=9, hours=n))
        for n in range(5)
    ]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*closed, *opened)
    pages = await _pages(chart, "/things", "hits", kind="order", open="true", limit=2)
    assert _names(pages, "hits") == [f"O{n}" for n in range(5)]
    assert [page["more"] for page in pages] == [True, True, False]
    # What is neither open nor closed is never asked for as open.
    assert (await _get(chart, "/things", kind="company", open="true"))["hits"] == []


async def test_it_is_said_where_a_login_cannot_tell_what_is_open(chart: Chart) -> None:
    task = await chart.ref("T1", "project.task", is_open=True)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(task)
    found = await _get(chart, "/things", kind="task", open="true")
    assert (_names([found], "hits"), found["more"]) == (["T1"], False)
    await chart.forget()
    chart.bridge.unknown_fields = {"state"}
    found = await _get(chart, "/things", kind="task", open="true")
    assert (found["hits"], found["more"]) == ([], True)


@pytest.mark.parametrize("own_login", [False, True])
async def test_a_search_finds_only_open_or_only_closed_ones(
    chart: Chart, own_login: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Among all that fit, not among the first that are looked at: older open ones stand
    behind them."""
    monkeypatch.setattr(read, "MOST_ASKED", 60)
    closed = await _many(chart, [f"Solar C{n:03}" for n in range(110)], "sale.order")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.WorldRef).where(m.WorldRef.id.in_(closed)).values(is_open=False))
    fields = {"is_open": True, "changed_there": ago(days=9)}
    opened = [await chart.ref(f"Solar O{n}", "sale.order", **fields) for n in range(3)]
    other = await chart.ref("Lunar O", "sale.order", **fields)
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", *(() if own_login else ("contacts", "sales")))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(*closed, *opened, other, firm)
    found = await _get(chart, "/search", q="solar", open="true", limit=50)
    assert _names([found], "hits") == [f"Solar O{n}" for n in range(3)]
    assert found["more"] is False
    found = await _get(chart, "/search", q="solar", open="false", limit=5)
    if not own_login:
        assert _names([found], "hits") == [f"Solar C{n:03}" for n in range(5)]
    assert len(found["hits"]) == 5 and found["more"] is True
    assert all(name.startswith("Solar C") for name in _names([found], "hits"))
    # Without it as before, those that are neither too.
    found = await _get(chart, "/search", q="solar21")
    assert _names([found], "hits") == ["Solar21"]
    for is_open in ("true", "false"):
        found = await _get(chart, "/search", q="solar21", open=is_open)
        assert (found["hits"], found["more"]) == ([], False)


@pytest.mark.parametrize("is_open", ["true", "false"])
async def test_a_search_says_where_a_login_cannot_tell_what_is_open(
    chart: Chart, is_open: str
) -> None:
    task = await chart.ref("T1", "project.task", is_open=is_open == "true")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(task)
    asked = {"q": "t1", "open": is_open}
    found = await _get(chart, "/search", **asked)
    assert (_names([found], "hits"), found["more"]) == (["T1"], False)
    await chart.forget()
    chart.bridge.unknown_fields = {"state"}
    found = await _get(chart, "/search", **asked)
    assert (found["hits"], found["more"]) == ([], True)


@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.parametrize("is_open", ["true", "false"])
async def test_hidden_records_change_no_search_for_what_is_open(
    chart: Chart, own_login: bool, is_open: str
) -> None:
    fields = {"is_open": is_open == "true", "changed_there": ago(days=2)}
    seen = [await chart.ref(f"Solar {n}", "sale.order", **fields) for n in range(3)]
    anna = await chart.person("anna", *(() if own_login else ("sales",)))
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(*seen)

    async def told() -> Any:
        await chart.forget()
        chart.bridge.calls.clear()
        with statements() as made:
            found = await _get(chart, "/search", q="solar", open=is_open, limit=5)
        return found, chart.bridge.sent(), len(made)

    before = await told()
    assert len(before[0]["hits"]) == 3
    for n in range(60):
        entity = ("sale.order", "account.move")[n % 2]
        entry = chart.entry("elsewhere")
        hidden = {**fields, "changed_there": ago(hours=n), "is_open": n % 3 > 0}
        await chart.ref(f"Solar 0{n}", entity, entry=entry, **hidden)
    assert await told() == before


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


@pytest.mark.parametrize("many", [100, 130])
async def test_what_is_behind_the_page_of_ones_own_is_said(chart: Chart, many: int) -> None:
    """The system names a hundred of each kind. The oldest, still open, are asked for."""
    firm = await chart.ref("Solar21")
    orders = await _many(chart, [f"C{n:03}" for n in range(many - 25)], "sale.order")
    for n in range(25):
        due = (NOW + dt.timedelta(days=n)).date()
        fields = {"is_open": True, "due_on": due, "changed_there": ago(days=30 + n)}
        orders.append(await chart.ref(f"O{n:02}", "sale.order", **fields))
    for order in orders:
        await chart.link(order, firm)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await _opens_all(chart)
    chart.bridge.calls.clear()
    thing = await _get(chart, f"/things/{firm}")
    sent = chart.bridge.sent()
    asked = [call for call in chart.bridge.calls if call.arguments["model"] == "sale.order"]
    more = many > 100
    # One question more, and only where the first came back full.
    assert len([call for call in asked if "draft" in str(call.arguments["domain"])]) == more
    assert [one["name"] for one in thing["open"]] == [f"O{n:02}" for n in range(20)]
    assert (thing["moreOpen"], thing["moreOf"]) == (True, ["order"])
    pages = await _pages(chart, f"/things/{firm}/links", "links", kind="order")
    names = _names(pages, "links")
    assert names[:25] == [f"O{n:02}" for n in range(25)]
    assert len(names) == len(set(names)) == (125 if more else 100)
    assert [page["more"] for page in pages] == [True] * (len(pages) - 1) + [more]
    # Whoever asks for another kind hears nothing of the orders.
    assert (await _get(chart, f"/things/{firm}/links", kind="invoice"))["more"] is False
    # Open ones that are hidden from her change nothing of it, nor what is asked.
    for n in range(3):
        soon = {"is_open": True, "due_on": ago(days=9).date(), "changed_there": ago(minutes=n)}
        await chart.link(await chart.ref(f"Hidden {n}", "sale.order", **soon), firm)
    await chart.forget()
    chart.bridge.calls.clear()
    assert (await _get(chart, f"/things/{firm}"), chart.bridge.sent()) == (thing, sent)
    assert await _pages(chart, f"/things/{firm}/links", "links", kind="order") == pages


async def test_more_open_ones_than_are_named_are_said(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    for n in range(20):
        await chart.link(await chart.ref(f"T{n}", "project.task", is_open=True), firm)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await _opens_all(chart)
    thing = await _get(chart, f"/things/{firm}")
    assert (len(thing["open"]), thing["moreOpen"]) == (20, False)
    closed = await _many(chart, [f"C{n}" for n in range(90)], "project.task")
    for one in closed:
        await chart.link(one, firm)
    await _opens_all(chart)
    chart.bridge.unknown_fields = {"state"}
    await chart.forget()
    # Which are open the login cannot tell of so many.
    thing = await _get(chart, f"/things/{firm}")
    assert (thing["open"], thing["moreOpen"]) == ([], True)


async def test_ones_own_wait_behind_the_last_of_the_released_ones(chart: Chart) -> None:
    """Four lines for each released order: the first look ends before the page is full."""
    await chart.on("desk")
    await chart.on("twin", of="desk")
    firm, there = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    await chart.join(firm, there)
    names = []
    for n in range(40):
        name, at = f"S{n:02}", ago(hours=n)
        names.append(name)
        if n % 8 == 7:
            order = await chart.ref(name, "sale.order", changed_there=at)
            await chart.link(order, firm)
            continue
        for system in ("desk", "twin"):
            fields = {"record_id": str(1000 + n), "changed_there": at}
            order = await chart.ref(name, "sale.order", system=system, **fields)
            for kind in ("belongs_to", "concerns"):
                await chart.link(order, there, kind)
    team = await chart.acme.team("Both")
    for name in ("desk", "twin"):
        await chart.acme.release(team, name, {"all"})
    anna = await chart.acme.person(ANNA, team)
    await chart.acme.credential(owner=anna)
    await _opens_all(chart)
    pages = await _pages(chart, f"/things/{firm}/links", "links", kind="order")
    assert _names(pages, "links") == names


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


# ------------------------------------------------------------ what is open at a thing


async def _opens_all(chart: Chart) -> None:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        everything = list(await db.scalars(select(m.WorldRef.id)))
    await chart.opens(*everything)


@pytest.mark.parametrize("own_login", [False, True])
async def test_what_is_open_has_the_soonest_due_first(chart: Chart, own_login: bool) -> None:
    """Of all that is linked, not of the last changed ones that `links` has."""
    firm = await chart.ref("Solar21")
    for n in range(24):
        due = (NOW + dt.timedelta(days=n - 3)).date()
        fields = {"is_open": True, "due_on": due, "changed_there": ago(days=60 - n)}
        await chart.link(await chart.ref(f"due {n:02}", "sale.order", **fields), firm)
    for n in range(22):
        fields = {"is_open": n % 2 == 0 or None, "changed_there": ago(hours=n)}
        await chart.link(await chart.ref(f"new {n:02}", "sale.order", **fields), firm)
    soon = {"due_on": ago(days=30).date()}
    paid = await chart.ref("paid", "account.move", is_open=False, **soon)
    await chart.link(paid, firm)
    task = await chart.ref("task", "project.task", is_open=True, **soon)
    await chart.link(task, firm, "concerns")
    # Linked twice, there once.
    await chart.link(task, firm)
    anna = await chart.person("anna", *(() if own_login else sorted(ALL_ODOO)))
    if own_login:
        await chart.acme.credential(owner=anna)
        await _opens_all(chart)
    opened = (await _get(chart, f"/things/{firm}"))["open"]
    assert [one["name"] for one in opened] == ["task", *(f"due {n:02}" for n in range(19))]
    assert opened[0]["dueOn"] == ago(days=30).date().isoformat()
    # What a thing names itself is linked to it too, and what has no date comes last.
    [one] = (await _get(chart, f"/things/{task}"))["links"]
    assert one["record"]["name"] == "Solar21"
    await chart.acme.change(m.WorldRef, firm, is_open=True)
    assert [one["name"] for one in (await _get(chart, f"/things/{task}"))["open"]] == ["Solar21"]


async def test_ones_own_and_the_released_are_in_one_order_by_their_due_date(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    names = []
    for n in range(8):
        entity = ("sale.order", "project.task")[n % 2]
        # The later due the later changed, so that no other order gives the same.
        fields = {"due_on": ago(days=-n).date(), "changed_there": ago(days=9 - n)}
        ref = await chart.ref(f"due {n}", entity, is_open=True, **fields)
        await chart.link(ref, firm)
        names.append(f"due {n}")
    anna = await chart.person("anna", "contacts", "sales")
    await chart.acme.credential(owner=anna)
    await _opens_all(chart)
    opened = (await _get(chart, f"/things/{firm}"))["open"]
    assert [one["name"] for one in opened] == names


async def test_what_the_login_may_not_read_is_not_said_to_be_open(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    order = await chart.ref("T1", "project.task", is_open=True, due_on=NOW.date())
    await chart.link(order, firm)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, order)
    assert (await _get(chart, f"/things/{firm}"))["open"]
    # Whether it is open is worked out from a field that not every version has.
    chart.bridge.unknown_fields = {"state"}
    await chart.forget()
    thing = await _get(chart, f"/things/{firm}")
    assert (len(thing["links"]), thing["open"]) == (1, [])


# ------------------------------------------------------------- what may be the same


@pytest.mark.parametrize("own_login", [False, True])
async def test_a_thing_has_its_own_suggestions(chart: Chart, own_login: bool) -> None:
    """However many there are before them in the list of all, and none between two others."""
    await chart.on("desk")
    firm = await chart.ref("Solar21")
    other = await chart.ref("Zolar", system="desk")
    for one in (firm, other):
        await chart.key(one, "domain", "solar21.de")
    for n in range(read.MOST_SUGGESTED + 5):
        for system in ("odoo", "desk"):
            await chart.key(await chart.ref(f"A{n:02}", system=system), "domain", f"a{n}.de")
    await chart.rejoin()
    anna = await chart.person("anna", *(() if own_login else ("contacts",)), desk=True)
    if own_login:
        await chart.acme.credential(owner=anna)
        await _opens_all(chart)
    everything = await _get(chart, "/suggestions")
    assert str(firm) not in repr(everything) and len(everything["pairs"]) == read.MOST_SUGGESTED
    # The side of the thing first, whichever it is seen from.
    for one, two in ((firm, other), (other, firm)):
        [pair] = (await _get(chart, f"/things/{one}"))["suggestions"]
        assert (pair["a"]["refId"], pair["b"]["refId"]) == (str(one), str(two))
        assert pair["reason"] == "domain"
    third = await chart.ref("Solar", record_id="999")
    await chart.key(third, "domain", "solar21.de")
    if own_login:
        await _opens_all(chart)
    for one, others in ((firm, (other, third)), (other, (firm, third))):
        pairs = (await _get(chart, f"/things/{one}"))["suggestions"]
        assert {pair["a"]["refId"] for pair in pairs} == {str(one)}
        assert {pair["b"]["refId"] for pair in pairs} == set(map(str, others))
    await chart.said(firm, third, "different")
    await chart.said(firm, other, "different")
    assert (await _get(chart, f"/things/{firm}"))["suggestions"] == []


# --------------------------------------------------------------- what waits for a yes


async def _agent(chart: Chart, team: uuid.UUID) -> m.Agent:
    return await chart.acme.agent(team, narrowing=REACH["frame"])


async def _waits(
    chart: Chart, agent: m.Agent, tool: str = "update_record", **fields: Any
) -> uuid.UUID:
    """A held call of the agent. `call`: its arguments; `mark`: what its run had read."""
    call, mark = fields.pop("call"), fields.pop("mark", None)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        tenant, team = chart.acme.tenant, agent.department_id
        task = m.Task(
            tenant_id=tenant,
            department_id=team,
            assigned_agent_id=agent.id,
            title="T",
            state="waiting_for_approval",
        )
        db.add(task)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="waiting_for_approval",
            source="cron",
            context=mark or {},
        )
        db.add(run)
        await db.flush()
        payload = {
            "tool": tool,
            "arguments": call,
            "run_id": str(run.id),
            "connection_id": str(chart.connections["odoo"]),
        }
        card = m.ApprovalRequest(
            **{
                "tenant_id": tenant,
                "agent_id": agent.id,
                "department_id": team,
                "task_id": task.id,
                "action_type": "tool_send",
                "title": "Nora wants to call update_record",
                "payload": payload,
                **fields,
            }
        )
        db.add(card)
        await db.flush()
        return card.id


def _on(record: str, entity: str = "sale.order") -> dict[str, Any]:
    return {"model": entity, "record_id": int(record), "values": {"note": "x"}}


async def _waiting(chart: Chart, ref: uuid.UUID, who: str = ANNA) -> list[str]:
    got = await _call(chart, "GET", f"/things/{ref}", who, "member")
    assert got.status_code == 200, got.text
    return [card["approvalId"] for card in got.json()["waiting"]]


async def test_what_waits_for_a_yes_is_shown_at_its_thing(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order", record_id="7")
    other = await chart.ref("S2", "sale.order", record_id="8")
    task = await chart.ref("T1", "project.task", record_id="7")
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    await chart.acme.person(ANNA, team)
    nora = await _agent(chart, team)
    first = await _waits(chart, nora, call=_on("7"), created_at=ago(hours=5))
    many = {"model": "sale.order", "updates": [{"id": 7, "values": {}}, {"id": 8, "values": {}}]}
    second = await _waits(chart, nora, "update_records", call=many, created_at=ago(hours=2))
    await _waits(chart, nora, call=_on("7"), status="approved")
    # Which waits longest comes first.
    assert await _waiting(chart, order) == [str(first), str(second)]
    assert await _waiting(chart, other) == [str(second)]
    assert await _waiting(chart, task) == []
    [card, _] = (await _get(chart, f"/things/{order}"))["waiting"]
    since = dt.datetime.fromisoformat(card.pop("since"))
    assert abs(since - ago(hours=5)) < dt.timedelta(minutes=5)
    assert card == {
        "approvalId": str(first),
        "agentId": str(nora.id),
        "agentName": "Nora",
        "asks": "change",
        "tool": "update_record",
        "system": "odoo",
    }


async def test_what_waits_says_nothing_of_the_other_records_it_names(chart: Chart) -> None:
    """Whoever sees one of two learns neither the id nor the values of the other."""
    order = await chart.ref("S1", "sale.order", record_id="7")
    await chart.ref("S2", "sale.order", record_id="80008", entry=chart.entry("elsewhere"))
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    await chart.acme.person(ANNA, team)
    nora = await _agent(chart, team)

    async def told(*updates: dict[str, Any], **said: str) -> str:
        call = {"model": "sale.order", "updates": [{"id": 7, "values": {}}, *updates]}
        card = await _waits(chart, nora, "update_records", call=call, created_at=NOW, **said)
        got = await _call(chart, "GET", f"/things/{order}", ANNA, "member")
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await db.execute(delete(m.ApprovalRequest))
        assert str(card) in got.text
        return got.text.replace(str(card), "")

    alone = await told()
    said = {"title": "Nora wants to change 80008", "detail": "80008: secret"}
    assert await told({"id": 80008, "values": {"note": "secret"}}, **said) == alone


async def test_of_what_waits_the_oldest_are_listed(chart: Chart) -> None:
    """And more of them cost no more than these."""
    order = await chart.ref("S1", "sale.order", record_id="7")
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    await chart.acme.person(ANNA, team)
    nora = await _agent(chart, team)
    cards: list[str] = []
    cost: list[int] = []

    async def look(so_far: int) -> dict[str, Any]:
        for n in range(len(cards), so_far):
            at = ago(hours=100 - n)
            cards.append(str(await _waits(chart, nora, call=_on("7"), created_at=at)))
        with statements() as made:
            thing: dict[str, Any] = await _get(chart, f"/things/{order}")
        cost.append(len(made))
        assert [one["approvalId"] for one in thing["waiting"]] == cards[:20]
        return thing

    assert (await look(1))["moreWaiting"] is False
    assert (await look(20))["moreWaiting"] is False
    assert (await look(21))["moreWaiting"] is True
    assert (await look(45))["moreWaiting"] is True
    assert cost[1] == cost[2] == cost[3] <= cost[0] + 19 * 8, cost


async def test_the_calls_of_one_run_cost_as_much_as_one(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order", record_id="7")
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    await chart.acme.person(ANNA, team)
    nora = await _agent(chart, team)
    first = await _waits(chart, nora, call=_on("7"))
    cost = []
    for more in (0, 4):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            card = await db.get_one(m.ApprovalRequest, first)
            columns = ("agent_id", "department_id", "task_id", "action_type", "title", "payload")
            same = {name: getattr(card, name) for name in columns}
            db.add_all(m.ApprovalRequest(tenant_id=card.tenant_id, **same) for _ in range(more))
        with statements() as made:
            assert len(await _waiting(chart, order)) == 1 + more
        cost.append(len(made))
    assert cost[0] == cost[1]


async def test_a_yes_to_another_database_is_not_for_this_record(chart: Chart) -> None:
    """The same id there is another record."""
    order = await chart.ref("S1", "sale.order", record_id="7")
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.person(ANNA, team)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    nora = await _agent(chart, team)
    await _waits(chart, nora, call=_on("7"))
    # The team's own login, so that a second one leaves no doubt where it works.
    tenant, of_team = chart.acme.tenant, chart.acme.login
    await chart.add(
        m.CredentialDepartment(tenant_id=tenant, credential_id=of_team, department_id=team)
    )
    assert len(await _waiting(chart, order)) == 1
    login = await chart.acme.credential(database="another")
    await chart.acme.add_access(nora, mode="fixed", credential_id=login, set_with_manage=True)
    assert await _waiting(chart, order) == []


async def test_a_yes_whose_call_would_be_refused_now_is_left_out(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody can tell where it goes, and the thing is shown all the same."""
    order = await chart.ref("S1", "sale.order", record_id="7")
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.person(ANNA, team)
    await chart.acme.release(team, "odoo", ALL_ODOO)
    await _waits(chart, await _agent(chart, team), call=_on("7"))
    assert len(await _waiting(chart, order)) == 1

    async def refused(*_: Any, **__: Any) -> None:
        raise PermissionError("not usable by the person this run acts for")

    monkeypatch.setattr("oc8.connections.runtime_env.login_now", refused)
    assert await _waiting(chart, order) == []


@pytest.mark.parametrize("why", ["other department", "no seat", "content", "record"])
async def test_nothing_hints_at_a_yes_one_of_whose_sides_is_hidden(chart: Chart, why: str) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order", record_id="7")
    await chart.link(order, firm)
    team = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(team, "odoo", ALL_ODOO if why != "record" else {"contacts"})
    nora = await _agent(chart, team)
    hers = await chart.acme.team("Hers")
    await chart.acme.release(hers, "odoo", ALL_ODOO)
    await chart.acme.person(ANNA, *([hers] if why == "other department" else [team]))
    if why == "no seat":
        # Sees the records by a login of their own, and no approval.
        eve = await chart.acme.person("eve@acme.test")
        await chart.acme.credential(owner=eve)
        await chart.opens(firm, order)
    who = "eve@acme.test" if why == "no seat" else ANNA

    async def told() -> list[Any]:
        answers = []
        for path in (f"/things/{firm}", f"/things/{order}"):
            await chart.forget()
            got = await _call(chart, "GET", path, who, "member")
            answers.append((got.status_code, got.json()))
        return answers

    before = await told()
    mark = {AREAS_KEY: ["other_mcp/default:secret"]} if why == "content" else None
    await _waits(chart, nora, call=_on("7"), mark=mark)
    assert await told() == before
    # The administrator decides everywhere, and still sees no record by that.
    got = await _call(chart, "GET", f"/things/{order}")
    assert (got.status_code, got.json()) == (404, {"detail": {"code": "nothing_to_see"}})


# ------------------------------------------------------ nothing of it tells of hidden ones


@pytest.mark.parametrize("own_login", [False, True])
async def test_hidden_records_change_nothing_of_a_thing(chart: Chart, own_login: bool) -> None:
    """Sooner due, with the same keys, and with something waiting at them: the whole
    answer and the calls it takes are as without them."""
    await chart.on("desk")
    firm, twin = await chart.ref("Solar21"), await chart.ref("Solar Bau")
    for one in (firm, twin):
        await chart.key(one, "domain", "solar21.de")
    orders = []
    for n in range(24):
        due = (NOW + dt.timedelta(days=n)).date()
        order = await chart.ref(f"S{n}", "sale.order", is_open=True, due_on=due)
        await chart.link(order, firm)
        orders.append(order)
    await chart.rejoin()
    team = await chart.acme.team("Sales", **REACH)
    if not own_login:
        await chart.acme.release(team, "odoo", {"contacts", "sales"})
    anna = await chart.acme.person(ANNA, team)
    if own_login:
        await chart.acme.credential(owner=anna)
        await chart.opens(firm, twin, *orders)

    async def told() -> tuple[Any, list[str]]:
        await chart.forget()
        chart.bridge.calls.clear()
        return await _get(chart, f"/things/{firm}"), chart.bridge.sent()

    before = await told()
    assert (len(before[0]["open"]), len(before[0]["suggestions"])) == (20, 1)
    nora = await _agent(chart, team)
    for n in range(30):
        soon = {"is_open": True, "due_on": ago(days=n + 1).date()}
        for system, entity in (("odoo", "account.move"), ("desk", "sale.order")):
            entry = chart.entry("elsewhere", system)
            hidden = await chart.ref("Hidden", entity, system=system, entry=entry, **soon)
            await chart.link(hidden, firm)
        await _waits(chart, nora, call=_on(str(9000 + n), "account.move"))
    for n in range(2):
        entry = chart.entry("elsewhere", "desk")
        await chart.key(
            await chart.ref(f"Hidden {n}", system="desk", entry=entry), "domain", "solar21.de"
        )
    await chart.rejoin()
    assert await told() == before


# --------------------------------------------------------------------- for the menu


async def test_the_menu_is_told_what_there_is_without_asking_anybody(chart: Chart) -> None:
    await chart.person("anna", "contacts", "sales")
    ben = await chart.person("ben")
    await chart.acme.credential(owner=ben)
    await chart.person("eve")
    kinds = ["address", "company", "deal", "order", "person"]
    rest = {"mayCorrect": False, "own": False, "directory": False}
    anna = {"on": True, "kinds": kinds, "openKinds": ["deal", "order"], **rest}
    empty = {"on": False, "kinds": [], "openKinds": [], **rest}

    async def state(who: str, role: str = "member") -> Any:
        got = await _call(chart, "GET", "/state", f"{who}@acme.test", role)
        assert got.status_code == 200, got.text
        return got.json()

    # Nor by whether there is a record at all.
    assert await state("anna") == anna
    await chart.ref("Solar21")
    await chart.ref("INV1", "account.move")
    assert await state("anna") == anna
    # Their own login may open less: no system is asked.
    ben_sees = await state("ben")
    assert {"company", "invoice", "order", "ticket"} < set(ben_sees["kinds"])
    assert {"invoice", "order", "ticket"} < set(ben_sees["openKinds"]) < set(ben_sees["kinds"])
    assert await state("eve") == empty
    # An administrator may correct, and sees no more for it.
    assert await state("eve", "org_admin") == {**empty, "mayCorrect": True}
    assert chart.bridge.calls == [] and chart.bridge.checks == 0


async def test_a_head_of_a_department_may_correct(chart: Chart) -> None:
    team = await chart.acme.team("Sales")
    ben = await chart.acme.person("ben@acme.test", team)
    for seat, may in (("dept_viewer", False), ("dept_approver", True)):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            row = m.OrgMemberDepartment
            [held] = await db.scalars(select(row).where(row.member_id == ben))
            held.seat_role = seat
        got = await _call(chart, "GET", "/state", "ben@acme.test", "member")
        assert got.json()["mayCorrect"] is may


async def test_the_menu_knows_whether_there_is_a_directory(chart: Chart) -> None:
    """Also without a map, and to nobody who may not see it."""
    await chart.person("anna")
    tenant, provider = chart.acme.tenant, get_identity_provider()

    async def told(role: str = "member", kind: str = "operator") -> dict[str, Any]:
        token = provider.mint(
            tenant_id=tenant,
            subject="anna@acme.test",
            role=role,
            kind=kind,
        )
        sent = {"Authorization": f"Bearer {token}"}
        async with api() as client:
            got = await client.get("/api/v1/world/state", headers=sent)
            seen = await client.get("/api/v1/directory", headers=sent)
        assert got.status_code == 200, got.text
        # Exactly to whom the page itself opens.
        assert got.json()["directory"] is (seen.status_code == 200), (role, kind)
        return dict(got.json())

    whose = [("member", "operator"), ("org_admin", "operator"), ("no_such_role", "operator")]
    whose.append(("org_admin", "plugin"))
    before = [await told(*one) for one in whose]
    assert not any(one["directory"] for one in before)
    async with chart.acme.app_session(tenant) as db:
        org = await db.get(m.Organization, tenant)
        if org is None:
            org = m.Organization(id=tenant, slug=tenant.hex, name="Acme", settings={})
            db.add(org)
        org.settings = {**org.settings, DIRECTORY_SETTING: True}
    after = [await told(*one) for one in whose]
    assert [one["directory"] for one in after[:3]] == [True, True, False]
    # Nothing else of it moves.
    assert [{**one, "directory": False} for one in after] == before


async def test_the_menu_costs_little(chart: Chart) -> None:
    """Without a map almost nothing, and never more for more records."""
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)

    async def cost() -> int:
        with statements() as made:
            await _call(chart, "GET", "/state", ANNA, "member")
        assert not [one for one in made if "world_ref" in one]
        return len(made)

    few = await cost()
    for n in range(5):
        await chart.ref(f"F{n}")
    # Three of them ask which systems are blocked, each by the key of the organisation.
    assert await cost() == few <= 29
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldSource))
    assert await cost() <= 11


# --------------------------------------------------------------- who else may see it


async def test_who_may_see_a_thing_by_a_release(chart: Chart) -> None:
    await chart.on("desk")
    await _organisations_login(chart)
    firm = await chart.ref("Solar21")
    desk = await chart.ref("Solar 21", system="desk")
    order = await chart.ref("S1", "sale.order")
    await chart.join(firm, desk)
    acme = chart.acme
    sales = await acme.team("Sales", **REACH)
    await acme.release(sales, "odoo", {"contacts", "sales"})
    await acme.release(await acme.team("Books"), "odoo", {"accounting"})
    support = await acme.team("Support")
    await acme.release(support, "desk", {"all"})
    nora = await _agent(chart, sales)
    await acme.release_agent(nora, "odoo", {"contacts"}, support)
    await acme.release_agent(nora, "odoo", {"contacts"}, None)
    # What it may not read itself it tells nobody.
    idle = await acme.agent(support, narrowing={})
    await acme.change(m.Agent, idle.id, name="Idle")
    await acme.release_agent(idle, "odoo", {"contacts"}, sales)
    # A login of one's own is nobody's to tell of.
    eve = await acme.person("eve@acme.test")
    await acme.credential(owner=eve)
    await acme.person(ANNA, sales, support)
    found = await _get(chart, f"/things/{firm}/readers")
    named = [
        (
            one["record"]["refId"],
            [row["name"] for row in one["departments"]],
            [
                (row["name"], [team["name"] for team in row["departments"]], row["outside"])
                for row in one["agents"]
            ],
        )
        for one in found["records"]
    ]
    assert named == [
        (str(firm), ["Sales"], [("Nora", ["Support"], True)]),
        (str(desk), ["Support"], []),
    ]
    assert found["also"] == "own_logins"
    assert "eve" not in repr(found).lower()
    [only] = (await _get(chart, f"/things/{order}/readers"))["records"]
    assert ([row["name"] for row in only["departments"]], only["agents"]) == (["Sales"], [])


async def test_nobody_is_told_of_a_personal_department(chart: Chart) -> None:
    """The releases refuse one; a row of old may name it all the same."""
    firm = await chart.ref("Solar21")
    sales = await chart.acme.team("Sales", **REACH)
    await chart.acme.release(sales, "odoo", {"contacts"})
    anna = await chart.acme.person(ANNA, sales)
    nora = await _agent(chart, sales)
    await chart.acme.release_agent(nora, "odoo", {"contacts"}, sales)
    before = await _get(chart, f"/things/{firm}/readers")
    [record] = before["records"]
    assert [row["name"] for row in record["agents"][0]["departments"]] == ["Sales"]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        own = m.Department(
            tenant_id=chart.acme.tenant,
            name="Anna alone",
            kind="personal",
            owner_member_id=anna,
            frame={"closed": True, **REACH["frame"]},
        )
        db.add(own)
        await db.flush()
    await chart.acme.release(own.id, "odoo", {"contacts"})
    await chart.acme.release_agent(nora, "odoo", {"contacts"}, own.id)
    assert await _get(chart, f"/things/{firm}/readers") == before


async def test_only_who_manages_releases_or_the_map_is_told_who_sees_it(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    hidden = await chart.ref("S1", "sale.order")
    await chart.person("anna", "contacts")
    for role, status in (("member", 403), ("org_admin", 200)):
        got = await _call(chart, "GET", f"/things/{firm}/readers", ANNA, role)
        assert got.status_code == status, role
    # And only of what they see themselves.
    told = []
    for ref in (hidden, uuid.uuid4()):
        with statements() as made:
            got = await _call(chart, "GET", f"/things/{ref}/readers", ANNA)
        told.append((got.status_code, got.json(), made))
    assert told[0] == told[1]
    assert told[0][:2] == (404, {"detail": {"code": "nothing_to_see"}})


async def test_a_hidden_record_of_the_thing_has_no_readers(chart: Chart) -> None:
    await chart.on("desk")
    firm, desk = await chart.ref("Solar21"), await chart.ref("Solar 21", system="desk")
    await chart.acme.release(await chart.acme.team("Support"), "desk", {"all"})
    await chart.person("anna", "contacts")
    before = await _get(chart, f"/things/{firm}/readers")
    await chart.join(firm, desk)
    assert await _get(chart, f"/things/{firm}/readers") == before
    assert len(before["records"]) == 1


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


async def test_a_cursor_is_of_one_thing_one_kind_and_one_organisation(chart: Chart) -> None:
    firm, other = await _customer(chart, 25), await chart.ref("Other")
    order = await chart.ref("S1", "sale.order")
    await chart.link(order, firm)
    for n in range(60):
        await chart.event(firm, "value_changed", ago(minutes=n), params={"field": "n", "to": n})
    await chart.person("anna", "contacts", "sales")
    thing = await _get(chart, f"/things/{firm}")
    links = {"kind": "order", "cursor": thing["linkCursors"]["order"]}
    history = {"cursor": thing["historyCursor"]}
    for path, params, code in (
        (f"{firm}/links", links, 200),
        (f"{firm}/history", history, 200),
        (f"{other}/links", links, 422),
        (f"{other}/history", history, 422),
        (f"{firm}/links", {**links, "kind": "invoice"}, 422),
    ):
        got = await _call(chart, "GET", f"/things/{path}", ANNA, params=params)
        assert got.status_code == code, (path, params)
    # A person may belong to two organisations.
    here, there = (_who(ANNA, tenant) for tenant in (chart.acme.tenant, uuid.uuid4()))
    place = Place(NOW, order)
    cursor = Paged(here, "things").cursor(place)
    assert Paged(here, "things").after(cursor) == place
    with pytest.raises(HTTPException):
        Paged(there, "things").after(cursor)


def _who(subject: str, tenant: uuid.UUID) -> Principal:
    return Principal(subject=subject, tenant_id=tenant, role="member")


async def test_a_cursor_is_as_long_for_every_place() -> None:
    question = ("things", uuid.uuid4())
    times = (NOW, dt.datetime(1, 1, 1, tzinfo=dt.UTC), dt.datetime(9999, 1, 1, tzinfo=dt.UTC))
    places = [Place(at, uuid.uuid4(), is_open) for at in times for is_open in (True, False)]
    made = [sealed(place, question) for place in places]
    assert len({len(one) for one in made}) == 1
    assert [unsealed(one, question) for one in made] == places
    exact = Place(NOW + dt.timedelta(microseconds=1), uuid.uuid4())
    assert unsealed(sealed(exact, question), question) == exact
