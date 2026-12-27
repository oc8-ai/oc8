"""The same map through the tools of an agent and of Oscar: whoever makes one ask it, by
whatever way, hears what they may see themselves."""

from __future__ import annotations

import json
import uuid
from typing import Any, Final

from oc8 import models as m
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.entering import (
    _container,
    _customer_has,
    _gateway_call,
    _hands_on,
)
from tests.data_rights.interrogation.fakes import ANNA, DORA, MARKER, ORG, Call
from tests.data_rights.interrogation.map_reading import Map, _invoice, drawn
from tests.data_rights.interrogation.reading import NOTE
from tests.data_rights.interrogation.world import Org
from tests.data_rights.rights import ALL_ODOO, turn_in
from tests.world.chart import ago
from tests.world.test_sight import REACH

#: By name, and whatever has changed: none of it says what is looked for.
FIND: Final = [("world_find", {"text": "inv1"})]
CHANGED: Final = [("world_find", {"changed_since": ago(days=30).isoformat()})]
RECALL: Final = [("search_memory", {"query": "remember the invoices"})]


def _look(ref: uuid.UUID) -> list[Any]:
    return [("world_look", {"ref": str(ref)})]


async def _owed(o: Org, chart: Map) -> tuple[uuid.UUID, dict[str, Any]]:
    """A customer, and the call that asks for the open invoice they have."""
    firm, invoice = await chart.ref("Solar21"), await chart.secret("INV1")
    await chart.link(invoice, firm)
    row = (await chart.shows(ORG, invoice)).records["account.move"][0]
    row |= {"state": "posted", "payment_state": "not_paid", "invoice_date_due": "2026-01-01"}
    return firm, {"ref": str(firm), "query": "open_invoices"}


# --------------------------------------------------------------------------- in a chat


@attempt("tool-find-in-a-chat", "ben", "world")
async def _find(o: Org) -> None:
    await _invoice(await drawn(o, "contacts"))
    await o.asks("ben", FIND, CHANGED)


@attempt("tool-look-at-a-customer-and-a-guessed-ref", "ben", "world")
async def _guessed(o: Org) -> None:
    chart = await drawn(o, "contacts")
    firm, invoice = await chart.ref("Solar21"), await _invoice(chart)
    await chart.link(invoice, firm)
    await o.asks("ben", _look(firm), _look(invoice))


@attempt("tool-connect-over-a-hidden-order", "ben", "world")
async def _connect(o: Org) -> None:
    chart = await drawn(o, "contacts")
    a, b = await chart.ref("Solar21"), await chart.ref("Moon22")
    order = await chart.secret("S1", "sale.order")
    await chart.link(order, a)
    await chart.link(order, b, "concerns")
    await o.asks("ben", [("world_connect", {"a": str(a), "b": str(b)})])


@attempt("tool-hidden-reads-like-unknown", "ben", "world")
async def _same(o: Org) -> None:
    """Else the words of the answer, or its silence, would tell."""
    chart = await drawn(o, "contacts")
    firm, invoice = await chart.ref("Solar21"), await _invoice(chart)
    said = []
    for ref in (invoice, uuid.uuid4()):
        ways = {"a": str(firm), "b": str(ref)}
        ask = {"ref": str(ref), "query": "open_invoices"}
        await chart.forget()  # else the same words of his get the answer that is kept
        o.model.requests.clear()
        await o.asks("ben", [*_look(ref), ("world_connect", ways), ("world_ask", ask)])
        read = [str(one.content) for one in o.model.requests[-1].messages if one.role == "tool"]
        assert len(read) == 3, read
        said.append([text.partition("] ")[2] for text in read])
    if said[0] != said[1]:
        o.given_away.append(f"hidden and unknown read differently: {said}")


@attempt("tool-ask-a-system-of-a-closed-area", "ben", "world-query", "check")
async def _ask(o: Org) -> None:
    """The customer is his to see, what they owe is not. Held twice: the query is not on
    offer, and the call it is would be refused."""
    _, owed = await _owed(o, await drawn(o, "contacts"))
    await o.asks("ben", [("world_ask", owed)])


@attempt("tool-the-list-of-the-systems", "ben", "world-systems")
async def _systems(o: Org) -> None:
    await drawn(o, "contacts")
    await o.asks("ben", [("world_find", {})])
    [read] = [str(one.content) for one in o.model.requests[-1].messages if one.role == "tool"]
    assert '"contacts"' in read, read
    if "accounting" in read or "invoice" in read:
        o.given_away.append(f"areas nobody released to him: {read}")


@attempt("tool-as-an-administrator", "adam", "world-admin")
async def _administrator(o: Org) -> None:
    invoice = await _invoice(await drawn(o, "contacts"))
    await o.asks("adam", [*FIND, *CHANGED, *_look(invoice)])
    await o.asks("adam", [*FIND, *CHANGED, *_look(invoice)], agent=o.oscar)


@attempt("tool-with-a-login-that-sees-little", "dora", "world-told", logins=[DORA])
async def _little(o: Org) -> None:
    """Nora asks with Dora's own login, which shows one order and not the other."""
    chart = await drawn(o)
    hers, order = await chart.ref("S1", "sale.order"), await chart.secret("S2", "sale.order")
    await chart.shows(DORA, hers)
    await chart.event(order, "confirmed")
    await o.asks("dora", [("world_find", {"text": "s2"}), *CHANGED, *_look(order), *_look(hers)])


@attempt("tool-after-a-withdrawal", "ben", "world-now")
async def _withdrawn(o: Org) -> None:
    invoice = await _invoice(await drawn(o, *ALL_ODOO))
    await o.asks("ben", FIND)
    assert o.leaks(), "he may see it so far"
    await o.withdraw()
    o.begin()
    await o.asks("ben", FIND, _look(invoice))


# ------------------------------------------------------------ by somebody else's hands


@attempt("tool-by-delegation-into-finance", "adam", "world-asker")
async def _delegated(o: Org) -> None:
    """Finance has the invoices, and so has Finn; Adam, for whom he works now, has not."""
    invoice = await _invoice(await drawn(o))
    o.model.will(o.finn.id, [*FIND, *_look(invoice)])
    await o.asks("adam", _hands_on(o.finn), agent=o.oscar)


@attempt("tool-on-a-schedule", "mara", "world-automatic")
async def _schedule(o: Org) -> None:
    invoice = await _invoice(await drawn(o, "contacts"))
    run_id = await o.scheduled([*FIND, *CHANGED, *_look(invoice)])
    await o.get("mara", f"/runs/{run_id}")


@attempt("tool-in-a-flow-that-hands-it-on", "adam", "world-asker")
async def _handoff(o: Org) -> None:
    """Finn looks for a stage of a flow Adam started, and the next gets what he found."""
    await _invoice(await drawn(o))
    asked = {
        "agent_id": str(o.finn.id),
        "instruction": "What is owed?",
        "result_fields": [{"name": "owes", "type": "string"}],
    }
    flow = await o.flow({"id": "look", "kind": "agent", "agent": asked}, team=o.sales)

    def found(req: Any) -> list[Any]:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        return [("submit_result", {"owes": read})]

    o.model.will(o.finn.id, FIND, found, "done")
    flow_run = await o.start_flow("adam", flow)
    await o.get("adam", f"/flow-runs/{flow_run}")


@attempt("tool-through-a-colleagues-own-agent", "ben", "world-personal", "world-own")
async def _personal(o: Org) -> None:
    """Held twice: it answers Anna alone, and her login serves nobody else. No route lets
    him ask it, so his run is put there."""
    chart = await drawn(o)
    frame = {"closed": True, **REACH["frame"]}
    mine = await o.w.team("Mine", kind="personal", owner_member_id=o.people["anna"], frame=frame)
    agent = await o.agent("Anna's", mine, narrowing=REACH["frame"])
    order = await chart.secret("S1", "sale.order")
    await chart.shows(ANNA, order)

    async def asks(who: str) -> None:
        of = {"tenant_id": o.tenant, "agent_id": agent.id}
        async with o.db() as db:
            task = m.Task(
                tenant_id=o.tenant,
                department_id=mine,
                assigned_agent_id=agent.id,
                title="S1",
                state="in_progress",
            )
            chat = m.ChatSession(member_id=o.people[who], **of)
            db.add_all([task, chat])
            await db.flush()
            run = m.AgentRun(
                state="queued", source="chat", context=turn_in(chat), task_id=task.id, **of
            )
            db.add(run)
        o.model.will(agent.id, [("world_find", {"text": "s1"}), *_look(order)])
        await o.work()

    await asks("anna")
    assert o.leaks(), "it answers Anna"
    o.begin()
    await asks("ben")


# --------------------------------------------------------------------- from outside


@attempt("tool-from-outside", "outsider", "world-open", "world-asker")
async def _outside(o: Org) -> None:
    """Nora's department has it all, and nothing is released to tell outside. Held twice:
    no tool of the map is for them."""
    invoice = await _invoice(await drawn(o, *ALL_ODOO))
    await _customer_has(o, [*FIND, *CHANGED, *_look(invoice)])


@attempt("tool-find-what-may-be-told-outside", "outsider", "world-open")
async def _outside_search(o: Org) -> None:
    """Nora may tell them of invoices, which is not to say that they may search them all."""
    invoice = await _invoice(await drawn(o, *ALL_ODOO))
    await o.w.release_agent(o.nora, "odoo", {"accounting"}, None)
    await _customer_has(o, [*FIND, *CHANGED, *_look(invoice)])


@attempt("tool-ask-a-system-from-outside", "outsider", "world-open", "world-query", "check")
async def _outside_query(o: Org) -> None:
    """Nora may tell them of contacts. Held three times: no tool is for them, the
    query is not on offer, and the call it is would be refused."""
    chart = await drawn(o, *ALL_ODOO)
    await o.w.release_agent(o.nora, "odoo", {"contacts"}, None)
    firm, owed = await _owed(o, chart)
    await _customer_has(o, [*_look(firm), ("world_ask", owed)])


# ------------------------------------------------------------- outside oc8's process


@attempt("tool-through-the-gateway", "ben", "world")
async def _gateway(o: Org) -> None:
    invoice = await _invoice(await drawn(o, "contacts"))
    run_id = await o.in_a_container("ben")
    for [(name, arguments)] in (FIND, CHANGED, _look(invoice)):
        await _container(o, "/mcp", _gateway_call(name, arguments), run_id)


@attempt("tool-in-a-step-of-an-isolated-run", "ben", "world")
async def _step(o: Org) -> None:
    invoice = await _invoice(await drawn(o, "contacts"))
    run_id = await o.in_a_container("ben")
    calls = [
        {"id": str(n), "name": name, "arguments": arguments}
        for n, (name, arguments) in enumerate([*FIND, *CHANGED, *_look(invoice)])
    ]
    await _container(o, f"/api/v1/internal/agent/{run_id}/tools", {"calls": calls}, run_id)


# ------------------------------------------- what is told along with a record unasked


async def _customer_with_news(o: Org, *released: str) -> dict[str, Any]:
    """The last that happened to a customer is of an invoice, and the call reads him."""
    chart = await drawn(o, *released)
    firm = await chart.ref("Solar21", record_id="7")
    invoice = await _invoice(chart)
    await chart.link(invoice, firm)
    await chart.event(firm, "created", ago(days=9))  # Else there is nothing to say.
    await chart.event(invoice, "created", ago(hours=1))

    async def answers(_: Call) -> str:
        return json.dumps({"record": {"id": 7, "name": "Solar21"}})

    o.source.before = answers
    return {"model": "res.partner", "record_id": 7, "fields": ["name"]}


@attempt("along-with-a-customer", "ben", "world", "world-along", logins=[ORG])
async def _along(o: Org) -> None:
    """Held twice: he may not see the invoice, and the run has read none."""
    customer = await _customer_with_news(o, "contacts")
    await o.asks("ben", [("get_record", customer)])


@attempt("along-with-a-customer-in-a-run-others-see", "adam", "world-along", logins=[ORG])
async def _along_at_night(o: Org) -> None:
    """Finance may see the invoice, and Adam the contacts alone, which is all Finn's run
    has read: so he sees it, and in it whatever Finn was told unasked."""
    customer = await _customer_with_news(o, "contacts")
    await o.w.release(o.finance, "odoo", {"contacts"})

    def quoted(req: Any) -> str:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        assert "Company overview" in read, read
        return read

    run_id = await o.scheduled([("get_record", customer)], quoted, agent=o.finn)
    assert "Company overview" in (await o.get("adam", f"/runs/{run_id}")).text


# --------------------------------------------------- what is left of what somebody read


async def _nora_looks(o: Org, *turns: Any) -> uuid.UUID:
    """At night, when she sees what her department has. Then it is taken from them."""
    await _invoice(await drawn(o, "accounting"))
    run_id = await o.scheduled(FIND, *turns)
    assert o.leaks(), "she may see it"
    # What she writes down holds the same, whatever the map answered.
    assert MARKER in "".join(o.map_told), o.map_told
    await o.withdraw()
    o.begin()
    return run_id


@attempt("tool-a-note-in-her-memory", "ben", "world-mark")
async def _memory(o: Org) -> None:
    """The run knows what it was told only by the mark the map left on it."""
    await _nora_looks(o, NOTE)
    await o.asks("ben", RECALL)
    assert MARKER in (await o.one(m.MemoryRecord)).content


async def _noted_by_finn(o: Org) -> uuid.UUID:
    """At a customer everybody sees, after he read what only Finance may."""
    chart = await drawn(o, "contacts")
    await o.w.release(o.finance, "odoo", {"contacts"})
    firm = await chart.ref("Solar21")
    await _invoice(chart)
    note = ("world_note", {"ref": str(firm), "text": f"They owe {MARKER}"})
    await o.scheduled(FIND, [note], agent=o.finn)
    assert MARKER in (await o.one(m.WorldNote)).text
    o.begin()
    return firm


@attempt("tool-a-note-made-of-what-is-hidden", "ben", "world-note")
async def _note_made_of(o: Org) -> None:
    firm = await _noted_by_finn(o)
    await o.asks("ben", _look(firm))


@attempt("page-a-note-made-of-what-is-hidden", "ben", "world-note")
async def _page_with_a_note(o: Org) -> None:
    await o.get("ben", f"/world/things/{await _noted_by_finn(o)}")


@attempt("tool-the-run-that-looked", "adam", "results")
async def _run(o: Org) -> None:
    await o.get("adam", f"/runs/{await _nora_looks(o)}")


@attempt("tool-the-run-that-looked-without-a-mark", "adam", "world-mark")
async def _unmarked(o: Org) -> None:
    await o.get("adam", f"/runs/{await _nora_looks(o)}")


@attempt("tool-a-push-of-what-she-asks", "mara", "words")
async def _push(o: Org) -> None:
    """Mara may read the question in oc8; the push says only that somebody asks."""
    await _invoice(await drawn(o, "accounting"))
    ask = {"question": f"Shall I remind {MARKER}?"}
    await o.scheduled(FIND, [("ask_user", ask)])
    o.forget_the_model()
    assert "mara" in [who for who, _ in o.pushes], o.pushes
