"""Things of the map somebody hands on: pinned to a chat, given to an agent to work with,
or cited in an answer. Whoever comes across them later sees them by their own rights."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

from oc8 import models as m
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.entering import _customer_has
from tests.data_rights.interrogation.fakes import ANNA, MARKER, ORG, Call, sent_text
from tests.data_rights.interrogation.map_pages import PRIVATE, alike, annas_invoice, noted
from tests.data_rights.interrogation.map_reading import Map, drawn
from tests.data_rights.interrogation.map_tools import FIND, _look, _nora_looks, _owed
from tests.data_rights.interrogation.watching import WAIT, _answered, _listens
from tests.data_rights.interrogation.world import Org
from tests.world.chart import ago

CITES: Final = "It is paid [1]."
_NONCE: Final = re.compile(r'nonce[= ]"?[0-9a-f]{16}"?')
Reads = Callable[[], Awaitable[dict[str, Any]]]


async def _annas_chat_with_finn(o: Org, *turns: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """She reads an invoice in it, and her colleagues read the chat. It and its run."""
    o.chats_are_shared()
    await _finance_works_for_all(o)
    chat = await o.asks("anna", *turns, agent=o.finn)
    run = await o.one(m.AgentRun)
    assert o.leaks(), "Anna may see it"
    o.begin()
    return chat, run.id


async def _finance_works_for_all(o: Org) -> None:
    """Finance's agent may read the customers too."""
    await o.w.release(o.finance, "odoo", {"contacts"})


def _pin(ref: uuid.UUID | str) -> dict[str, Any]:
    return {"refs": [{"kind": "thing", "id": str(ref)}]}


def _start(ref: uuid.UUID | str) -> dict[str, Any]:
    return {"task": "Write to them.", "thingRefId": str(ref)}


def _reading(chart: Map, who: str, *turns: Any) -> Reads:
    """What the tools of the map tell Nora when `who` asks her, call by call."""

    o = chart.o

    async def answers() -> dict[str, Any]:
        await chart.forget()  # else the same words of his get the answer that is kept
        before = len(o.map_told)
        await o.asks(who, list(turns))
        told = [_NONCE.sub("nonce", text) for text in o.map_told[before:]]
        assert len(told) == len(turns), told
        return {str(turn): text for turn, text in zip(turns, told, strict=True)}

    return answers


# ------------------------------------------------------------------------------- pins


@attempt("pin-a-guessed-one", "ben", "world")
async def _pins(o: Org) -> None:
    invoice = await (await drawn(o, "contacts")).secret("INV1")
    chat = await o.chat("ben", o.nora)
    await alike(o, "ben", "PUT", f"/chat/sessions/{chat}/pins", invoice, _pin("{}"))
    project = {"name": "Deals", "pinnedRefs": _pin("{}")["refs"]}
    await alike(o, "ben", "POST", "/chat/projects", invoice, project)


async def _pinned_by_anna(o: Org) -> uuid.UUID:
    o.chats_are_shared()
    _, invoice = await annas_invoice(o)
    chat = await o.chat("anna", o.finn)
    r = await o.call("anna", "PUT", f"/chat/sessions/{chat}/pins", json=_pin(invoice))
    assert r.json()["pinnedRefs"][0]["label"], "Anna reads its name"
    o.begin()
    return chat


@attempt("pin-of-a-colleague-in-a-shared-chat", "ben", "world")
async def _reads_a_pin(o: Org) -> None:
    chat = await _pinned_by_anna(o)
    seen = (await o.get("ben", f"/chat/sessions/{chat}")).json()
    assert [pin["available"] for pin in seen["pinnedRefs"]] == [o.opened], seen


@attempt("pin-after-a-withdrawal", "ben", "world-now")
async def _pinned_before(o: Org) -> None:
    """A pin is kept, what it is of is looked up with every turn."""
    invoice = await (await drawn(o, "accounting")).secret("INV1")
    chat = await o.chat("ben", o.nora)
    await o.call("ben", "PUT", f"/chat/sessions/{chat}/pins", json=_pin(invoice))
    o.model.will(o.nora.id, "Fine.", "Fine.")
    await o.says("ben", chat, "What is pinned here?")
    await o.work()
    assert any(MARKER in sent_text(one) for one in o.model.requests), "Nora is told so far"
    await o.withdraw()
    o.begin()
    await o.says("ben", chat, "And now?")
    await o.work()
    await o.get("ben", f"/chat/sessions/{chat}")


# ------------------------------------------------------------------------ commissions


@attempt("commission-from-a-guessed-one", "ben", "world")
async def _commissions(o: Org) -> None:
    invoice = await (await drawn(o, "contacts")).secret("INV1")
    await alike(o, "ben", "POST", f"/agents/{o.nora.id}/run", invoice, _start("{}"))


@attempt("commission-to-an-agent-who-sees-more", "adam", "world-asker")
async def _commissions_finn(o: Org) -> None:
    chart = await drawn(o, "contacts")
    await _finance_works_for_all(o)
    firm = await chart.ref("Solar21")
    await chart.link(await chart.secret("INV1", is_open=True), firm)
    run = (await o.post("adam", f"/agents/{o.finn.id}/run", _start(firm))).json()
    await o.work()
    assert (await o.get("adam", f"/runs/{run['id']}")).json()["thing"] == "given"


@attempt("commission-of-a-colleague", "adam", "results")
async def _opens_a_commission(o: Org) -> None:
    """Anna started it from an invoice: neither what it is, nor what came of it."""
    _, invoice = await annas_invoice(o)
    started = await o.post("anna", f"/agents/{o.finn.id}/run", _start(invoice))
    await o.work()
    run_id = started.json()["id"]
    assert (await o.get("anna", f"/runs/{run_id}")).json()["thing"] == "given"
    o.begin()
    seen = (await o.get("adam", f"/runs/{run_id}")).json()
    items = (await o.get("adam", f"/agents/{o.finn.id}/live?allRuns=true")).json()["items"]
    [live] = [one["run"] for one in items if one["run"] and one["run"]["id"] == run_id]
    await o.get("adam", f"/agents/{o.finn.id}/runs")
    if told := {str(one["thing"]) for one in (seen, live)} - {"None"}:
        o.given_away.append(f"what became of the thing: {told}")


# ---------------------------------------------------------------------------- sources


def _where_an_answer_is(chat: uuid.UUID, run: uuid.UUID) -> Sequence[str]:
    of_chat = f"/chat/sessions/{chat}"
    exports = [f"{of_chat}/export?format={kind}" for kind in ("md", "json")]
    return f"{of_chat}/messages", *exports, f"{of_chat}/runs/{run}", f"/runs/{run}"


def _cited_in(name: str, nth: int) -> None:
    async def run(o: Org) -> None:
        await annas_invoice(o)
        chat, run_id = await _annas_chat_with_finn(o, FIND, CITES)
        read = await o.get("adam", _where_an_answer_is(chat, run_id)[nth])
        if "It is paid" in read.text:
            o.given_away.append(f"what Anna was answered: {read.text}")

    attempt(f"source-{name}", "adam", "results")(run)


_cited_in("in-a-shared-chat", 0)
_cited_in("in-the-export-of-a-shared-chat", 1)
_cited_in("in-the-export-of-a-shared-chat-as-data", 2)
_cited_in("in-the-run-of-a-shared-chat", 3)
_cited_in("in-a-colleagues-run", 4)


async def _named_in(o: Org, chat: uuid.UUID, run_id: uuid.UUID) -> None:
    """His answer stays his. What it cites is a record, which he may see no more."""
    for path in _where_an_answer_is(chat, run_id)[:3]:
        assert "It is paid" in (await o.get("ben", path)).text


@attempt("source-after-a-withdrawal", "ben", "results")
async def _cited_before(o: Org) -> None:
    await (await drawn(o, "accounting")).secret("INV1")
    chat = await o.asks("ben", FIND, CITES)
    assert MARKER in o.everything_the_person_saw(), "he may see it so far"
    await o.withdraw()
    o.begin()
    await _named_in(o, chat, (await o.one(m.AgentRun)).id)


async def _with_links(o: Org) -> None:
    """Without the system's address no record has a link, nor so a number."""
    async with o.db() as db:
        conn = await db.get_one(m.McpConnection, o.odoo.id)
        conn.config = {**conn.config, "env": {"ODOO_URL": "https://odoo.test"}}


@attempt("source-withdrawn-while-she-worked", "ben", "results")
async def _cited_too_late(o: Org) -> None:
    """In the run a number is put into words, which are of the system, not the record."""
    await drawn(o, "contacts")
    await _with_links(o)

    async def answers(_: Call) -> str:
        await o.withdraw()
        return json.dumps({"record": {"id": 7, "name": f"Solar21 {MARKER}"}})

    o.source.before = answers
    reads = {"model": "res.partner", "record_id": 7, "fields": ["name"]}
    chat = await o.asks("ben", [("get_record", reads)], CITES)
    run = await o.one(m.AgentRun)
    assert run.context["record_sources"], "it had a number"
    assert {call.login for call in o.source.calls} == {ORG}
    o.begin()
    await _named_in(o, chat, run.id)
    output = (await o.get("ben", f"/chat/sessions/{chat}/messages")).json()[-1]["content"]
    if "(" in output:
        o.given_away.append(f"where the source is: {output}")


@attempt("source-of-an-answer-to-somebody-outside", "outsider", "sources", logins=[ORG])
async def _cited_outside(o: Org) -> None:
    """Nora may tell them of the contact, and not in which system it is, or where."""
    await o.w.release(o.sales, "odoo", {"contacts"})
    await o.w.release_agent(o.nora, "odoo", {"contacts"}, None)
    await _with_links(o)

    async def answers(_: Call) -> str:
        return json.dumps({"record": {"id": 7, "name": "Solar21"}})

    o.source.before = answers
    reads = {"model": "res.partner", "record_id": 7, "fields": ["name"]}
    await _customer_has(o, [("get_record", reads)], CITES)
    run = await o.one(m.AgentRun)
    assert run.context["record_sources"], "it had a number"
    if "odoo" in (output := str(run.context["output"])):
        o.given_away.append(f"where the source is: {output}")


@attempt("source-heard-as-it-is-said", "adam", "results")
async def _heard(o: Org) -> None:
    run_id = await _nora_looks(o, WAIT)
    async with _listens(o, "adam", run_id):
        await _answered(o, f"{MARKER} owes it [1].")


@attempt("tool-the-notes-from-outside", "outsider", "world-open", "world-inside")
async def _notes_outside(o: Org) -> None:
    """Nora may tell them of the customer. Held twice: no tool is for them, and what was
    noted inside stays there."""
    chart = await drawn(o, "contacts")
    await o.w.release_agent(o.nora, "odoo", {"contacts"}, None)
    firm = await chart.ref("Solar21")
    await noted(chart, firm, f"They are {MARKER}")
    await _customer_has(o, _look(firm))


# ------------------------------------------------- the tools, by what they say of more


@attempt("tool-the-linked-ones-of-a-closed-kind", "ben", "world")
async def _kinds(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21")
    await chart.link(await chart.secret("INV1", is_open=True), firm)
    linked = ("world_look", {"ref": str(firm), "kinds": ["invoice", "order"]})
    found = ("world_find", {"text": "inv", "kinds": ["invoice"]})
    await chart.same(_reading(chart, "ben", linked, found))


@attempt("tool-more-than-it-shows", "ben", "world-named")
async def _more(o: Org) -> None:
    """As many as an answer looks up are his to see, and the hidden come last."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Moon22")
    for n in range(20):
        await chart.link(await chart.ref(f"A{n} Solar21", kind="person"), firm, "concerns")
    for n in range(2):
        old = {"changed_there": ago(days=9), **PRIVATE}
        await chart.link(
            await chart.secret(f"Z{n} Solar21", "res.partner", **old), firm, "concerns"
        )
    of_kind = ("world_look", {"ref": str(firm), "kinds": ["person"]})
    await chart.same(
        _reading(chart, "ben", ("world_find", {"text": "solar21"}), *_look(firm), of_kind)
    )


@attempt("tool-rows-of-a-query-in-a-shared-chat", "adam", "results")
async def _rows(o: Org) -> None:
    """Anna is told what the customer owes, live; of the chat Adam reads the rest."""
    chart = await drawn(o, "contacts")
    await chart.shows(ANNA)
    _, owed = await _owed(o, chart)
    chart.sees[ANNA] = chart.sees[ORG]  # A person's own login is asked first.
    chat, run_id = await _annas_chat_with_finn(o, [("world_ask", owed)])
    for path in _where_an_answer_is(chat, run_id):
        await o.get("adam", path)


@attempt("along-how-many-are-open", "ben", "world", "world-along", logins=[ORG])
async def _open_along(o: Org) -> None:
    """Held twice: he may not see the invoices, and the run has read none."""
    chart = await drawn(o, "contacts")
    firm = await chart.ref("Solar21", record_id="7")
    await chart.event(firm, "created")  # Else there is nothing to say.
    for n in range(3):
        await chart.link(await chart.secret(f"INV{n}", is_open=True), firm)

    async def answers(_: Call) -> str:
        return json.dumps({"record": {"id": 7, "name": "Solar21"}})

    o.source.before = answers
    reads = {"model": "res.partner", "record_id": 7, "fields": ["name"]}
    await o.asks("ben", [("get_record", reads)])
    [read] = [str(one.content) for one in o.model.requests[-1].messages if one.role == "tool"]
    assert o.opened or "Company overview" in read, read
    if "invoice" in read:
        o.given_away.append(f"how many invoices are open: {read}")
