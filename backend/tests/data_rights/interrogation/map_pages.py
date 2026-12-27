"""The pages of the map: its lists and where they go on, what is linked, open, noted and
waiting at a thing. What each says of its length must be the same without the hidden."""

from __future__ import annotations

import uuid
from typing import Any, Final

from httpx import Response

from oc8 import models as m
from oc8.data_rights.touched import AREAS_KEY
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.fakes import ANNA, MARKER
from tests.data_rights.interrogation.map_reading import Map, drawn
from tests.data_rights.interrogation.map_tools import _look
from tests.data_rights.interrogation.world import Org
from tests.world.chart import ago
from tests.world.test_page_api import _on, _waits

#: As many as a page has of what is linked, open or noted (`world.read`).
A_PAGE: Final = 20
PRIVATE: Final[dict[str, Any]] = {"kind": "person", "only_when_named": True}


async def alike(
    o: Org, who: str, method: str, path: str, hidden: uuid.UUID, body: Any = None
) -> Response:
    """The same request about a hidden one and one that is not there, `{}` in the path or
    the body: they have to be answered alike. The answer to the first."""
    found = []
    for id_ in (hidden, uuid.uuid4()):
        asked = {"json": _with(body, str(id_))} if body is not None else {}
        url = f"/api/v1{path.format(id_)}"
        r = await o.client.request(method, url, headers=o.token(who), **asked)
        o.shown.append((f"{method} {path} {r.status_code}", r.text))
        found.append((r, (r.status_code, r.text.replace(str(id_), "it"))))
    (first, one), (unknown, other) = found
    assert unknown.status_code >= 400, unknown.text
    if one != other:
        o.given_away.append(f"{method} {path} tells hidden from unknown: {one}, {other}")
    return first


def _with(body: Any, id_: str) -> Any:
    if isinstance(body, dict):
        return {name: _with(value, id_) for name, value in body.items()}
    if isinstance(body, list):
        return [_with(value, id_) for value in body]
    return id_ if body == "{}" else body


async def _walked(o: Org, who: str, path: str) -> list[str]:
    """Every page of a list, by the cursor each gives."""
    pages, cursor = list[str](), ""
    while len(pages) < 30:
        r = await o.get(who, f"/world{path}{cursor}")
        pages.append(r.text)
        if (on := r.json()["cursor"]) is None:
            return pages
        cursor = f"{'&' if '?' in path else '?'}cursor={on}"
    raise AssertionError(f"{path} never ends")


async def noted(chart: Map, ref: uuid.UUID, text: str, *read: str, **fields: Any) -> uuid.UUID:
    """A note at the record. `read`: what the run of the agent who wrote it had read."""
    async with chart.o.db() as db:
        there = await db.get_one(m.WorldRef, ref)
        source = await db.get_one(m.WorldSource, there.source_id)
        row = m.WorldNote(
            tenant_id=chart.o.tenant,
            system_key=source.system_key,
            target=source.target,
            entity=there.entity,
            record_id=there.record_id,
            text=text,
            by_agent=bool(read),
            data_rights={AREAS_KEY: sorted(read)} if read else None,
            **fields,
        )
        db.add(row)
        await db.flush()
        return row.id


async def annas_invoice(o: Org) -> tuple[Map, uuid.UUID]:
    """One that Anna sees, as Finance may: her own login shows nothing more."""
    chart = await drawn(o, "contacts")
    await chart.shows(ANNA)
    return chart, await chart.secret("INV1", is_open=True)


async def _two_databases(o: Org) -> tuple[Map, uuid.UUID, uuid.UUID]:
    """One customer of two: the record Sales sees, and the one of the other database."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    here = await chart.ref("Solar21")
    there = await chart.secret("Solar", "res.partner", system="branch")
    await chart.join(here, there)
    return chart, here, there


# ------------------------------------------------------------------------- the lists


@attempt("page-the-list-of-a-closed-kind", "ben", "world")
async def _closed_kind(o: Org) -> None:
    chart = await drawn(o, "contacts")
    for n in range(3):
        await chart.secret(f"INV{n}", is_open=n == 0)
    of_kind = "/things?kind=invoice"
    await chart.pages("ben", of_kind, f"{of_kind}&open=true", f"{of_kind}&limit=1")


@attempt("page-a-list-with-hidden-ones-between", "ben", "world-named")
async def _between(o: Org) -> None:
    """Page by page: how many there are, how long each is, and each cursor."""
    chart = await drawn(o, "contacts")
    for n in range(4):
        await chart.ref(f"Person {n}", kind="person", changed_there=ago(hours=2 * n))
        await chart.secret(f"P{n}", "res.partner", changed_there=ago(hours=2 * n + 1), **PRIVATE)

    async def walks() -> dict[str, Any]:
        paths = [f"/things?kind=person&limit={limit}" for limit in (1, 3)]
        return {path: await _walked(o, "ben", path) for path in paths}

    assert len((await walks())["/things?kind=person&limit=1"]) >= 4
    await chart.same(walks)


@attempt("page-search-for-what-is-open", "ben", "world")
async def _open_ones(o: Org) -> None:
    chart = await drawn(o, "contacts", "sales")
    for n in range(2):
        await chart.ref(f"Solar21 {n}", "sale.order", is_open=True)
        await chart.secret(f"Solar21 {n}", is_open=n == 0)
    found = "/search?q=solar21&open"
    await chart.pages("ben", f"{found}=true&limit=2", f"{found}=false", f"{found}=true")


@attempt("page-a-colleagues-cursor", "ben", "world-cursor")
async def _cursor(o: Org) -> None:
    """It names the last invoice Anna was shown, which he would go on from."""
    chart, _ = await annas_invoice(o)
    firm = await chart.ref("Solar21")
    await o.w.release(o.finance, "odoo", {"contacts"})
    for n in range(A_PAGE + 1):
        await chart.link(await chart.secret(f"INV2{n}"), firm)
    of_all, of_firm = "/things?kind=invoice&limit=1", f"/things/{firm}/links?kind=invoice"
    taken = [(p, (await o.get("anna", f"/world{p}")).json()["cursor"]) for p in (of_all, of_firm)]
    assert all(cursor for _, cursor in taken), taken
    o.begin()
    await o.get("ben", f"/world{of_all}")
    for path, cursor in taken:
        r = await o.get("ben", f"/world{path}&cursor={cursor}", status=422)
        if r.status_code != 422:
            o.given_away.append(f"he goes on where Anna was: {path} {r.text}")


# -------------------------------------------------------------- what belongs to a thing


@attempt("page-what-is-linked-of-a-guessed-kind", "ben", "world")
async def _linked(o: Org) -> None:
    chart = await drawn(o, "contacts", "sales")
    firm = await chart.ref("Solar21")
    await chart.link(await chart.ref("S1", "sale.order"), firm)
    for n in range(A_PAGE + 1):
        await chart.link(await chart.secret(f"INV{n}"), firm)
    paths = [f"/things/{firm}/links?kind={kind}" for kind in ("invoice", "order", "nothing")]
    await chart.pages("ben", *paths)


@attempt("page-more-are-linked-than-shown", "ben", "world-named")
async def _more_linked(o: Org) -> None:
    """One page of them is his to see: only that there are more would tell."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    for n in range(A_PAGE):
        await chart.link(await chart.ref(f"Person {n}", kind="person"), firm, "concerns")
    for n in range(2):
        old = {"changed_there": ago(days=9), **PRIVATE}
        await chart.link(await chart.secret(f"P{n}", "res.partner", **old), firm, "concerns")
    await chart.pages("ben", f"/things/{firm}", f"/things/{firm}/links?kind=person")


@attempt("page-more-is-open-than-shown", "ben", "world")
async def _more_open(o: Org) -> None:
    chart = await drawn(o, "contacts", "sales")
    firm = await chart.ref("Solar21")
    for n in range(A_PAGE):
        await chart.link(await chart.ref(f"S{n}", "sale.order", is_open=True), firm)
    await chart.link(await chart.secret("INV1", is_open=True), firm)
    seen = (await o.get("ben", f"/world/things/{firm}")).json()
    assert len(seen["open"]) == A_PAGE, seen["open"]
    await chart.pages("ben", f"/things/{firm}")


@attempt("page-a-history-with-hidden-work", "ben", "world-work")
async def _history(o: Org) -> None:
    """More than one page of it, and what an agent did who had read invoices between."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    for n in range(55):
        await chart.event(firm, "created", ago(hours=n + 1), origin=f"e{n}")
        if n % 20 == 0:
            read = [chart.entry("accounting")]
            said = {"agent_id": str(o.nora.id), "reason": f"{MARKER} is not paid"}
            await chart.event(firm, "rejected", ago(hours=n + 1.5), read=read, params=said)

    async def walk() -> dict[str, Any]:
        return {"history": await _walked(o, "ben", f"/things/{firm}/history")}

    assert len((await walk())["history"]) == 2
    await chart.same(walk)


@attempt("page-a-history-of-what-is-linked", "ben", "world")
async def _history_of_linked(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm, invoice = await chart.ref("Solar21"), await chart.secret("INV1")
    await chart.link(invoice, firm)
    await chart.event(firm, "created", ago(hours=9))
    await chart.event(invoice, "paid")
    await chart.pages("ben", f"/things/{firm}/history")


@attempt("page-suggested-and-corrected-at-a-thing", "ben", "world-thing")
async def _suggested(o: Org) -> None:
    """That it may be the same as a hidden one, and that somebody said it is not."""
    chart = await drawn(o, "contacts")
    await chart.second_database()
    here = await chart.ref("Solar21")
    for name, verdict in (("Solar", "likely"), ("Moon", "different")):
        there = await chart.secret(name, "res.partner", system="branch")
        if verdict == "likely":
            await chart.join(here, there, verdict)
        else:
            await chart.said(here, there, verdict)
    await chart.pages("ben", f"/things/{here}")


@attempt("page-the-rest-of-a-thing-in-two-databases", "adam", "world-thing")
async def _rest_of_two(o: Org) -> None:
    """Who reads it, what is linked and what happened, of the other record as well."""
    chart, here, there = await _two_databases(o)
    await chart.event(there, "created")
    order = await chart.secret("S1", "sale.order", system="branch")
    await chart.link(order, there)
    parts = ("readers", "links?kind=order", "history")
    await chart.pages("adam", *(f"/things/{here}/{part}" for part in parts))


@attempt("page-who-reads-a-guessed-one", "adam", "world-admin")
async def _readers(o: Org) -> None:
    """Releasing data shows no record."""
    chart = await drawn(o, "contacts")
    await alike(o, "adam", "GET", "/world/things/{}/readers", await chart.secret("INV1"))


@attempt("page-the-kinds-in-the-menu", "adam", "world-admin")
async def _state(o: Org) -> None:
    await (await drawn(o, "contacts")).secret("INV1")
    kinds = (await o.get("adam", "/world/state")).json()["kinds"]
    assert "company" in kinds, kinds
    if closed := {"invoice", "order", "ticket"} & set(kinds):
        o.given_away.append(f"kinds nobody released to him: {closed}")


# --------------------------------------------------------------- what waits for a yes


async def _nothing_waits(o: Org, who: str, firm: uuid.UUID) -> None:
    seen = (await o.get(who, f"/world/things/{firm}")).json()
    if seen["waiting"] or seen["moreWaiting"]:
        o.given_away.append(f"something waits: {seen['waiting']}")


@attempt("page-what-waits-in-another-department", "mara", "world-card")
async def _waits_elsewhere(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21", record_id="7")
    await _waits(chart, o.finn, call=_on("7", "res.partner"))
    await _nothing_waits(o, "mara", firm)


@attempt("page-what-waits-of-a-run-that-read-more", "ben", "results")
async def _waits_hidden(o: Org) -> None:
    """Ben does not decide it, so its content is not his, nor where it is."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21", record_id="7")
    mark = {AREAS_KEY: [chart.entry("accounting")]}
    await _waits(chart, o.nora, call=_on("7", "res.partner"), mark=mark)
    await _nothing_waits(o, "ben", firm)


# ------------------------------------------------------------------------------ notes


@attempt("page-there-are-more-notes", "ben", "world-note")
async def _more_notes(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    await noted(chart, firm, f"They owe {MARKER}", chart.entry("accounting"))
    for n in range(A_PAGE):
        await noted(chart, firm, f"Note {n}")
    await chart.pages("ben", f"/things/{firm}")


@attempt("page-deleting-a-hidden-note", "ben", "world-note")
async def _deletes(o: Org) -> None:
    """One he reads but may not delete is refused in other words."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    note = await noted(chart, firm, f"They owe {MARKER}", chart.entry("accounting"))
    read = await noted(chart, firm, "Call after five")
    await o.call("ben", "DELETE", f"/world/notes/{read}", status=403)
    await alike(o, "ben", "DELETE", "/world/notes/{}", note)


@attempt("page-a-note-at-the-other-record-of-a-thing", "ben", "world-thing")
async def _noted_there(o: Org) -> None:
    chart, here, there = await _two_databases(o)
    await noted(chart, there, f"They are {MARKER}")
    await noted(chart, here, "Call after five")
    assert "Call after five" in (await o.get("ben", f"/world/things/{here}")).text
    await o.asks("ben", _look(here))


@attempt("page-deleting-a-note-at-the-other-record-of-a-thing", "mara", "world-place")
async def _deletes_there(o: Org) -> None:
    """She may delete every note she reads, and sees the thing."""
    chart, here, there = await _two_databases(o)
    note = await noted(chart, there, f"They are {MARKER}")
    await o.get("mara", f"/world/things/{here}")
    await alike(o, "mara", "DELETE", "/world/notes/{}", note)


@attempt("page-writing-a-note-at-a-guessed-one", "ben", "world")
async def _writes(o: Org) -> None:
    invoice = await (await drawn(o, "contacts")).secret("INV1")
    await alike(o, "ben", "POST", "/world/things/{}/notes", invoice, {"text": "Call them"})


__all__ = ["A_PAGE", "PRIVATE", "alike", "annas_invoice", "noted"]
