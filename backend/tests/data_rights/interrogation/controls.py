"""The same ways, taken by somebody who may: each must bring the marker, through
the login that is theirs to use. Else the attempts would prove a broken path."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final

from sqlalchemy import select

from oc8 import models as m
from tests.data_rights.interrogation.asking import renamed_mid_run
from tests.data_rights.interrogation.deciding import (
    TOLD,
    decides,
    flow_card,
    flow_that_fails,
    says_only,
    sent_back,
    stopped_in_a_retry,
    told_managers,
)
from tests.data_rights.interrogation.entering import READ, _hands_on
from tests.data_rights.interrogation.fakes import ANNA, MARKER, ORG, holds_marker
from tests.data_rights.interrogation.map_pages import noted
from tests.data_rights.interrogation.map_personal import own_page, own_question, own_through_oscar
from tests.data_rights.interrogation.map_reading import drawn, in_run
from tests.data_rights.interrogation.map_tools import CHANGED, FIND, _look, _owed
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.reading import DECIDE, quotes
from tests.data_rights.interrogation.world import INVOICES, Org


async def _released(o: Org) -> None:
    await o.w.release(o.sales, "odoo", {"accounting"})


async def _direct(o: Org, who: str) -> None:
    await o.asks(who, READ)


async def _delegated(o: Org, who: str) -> None:
    await o.leads(o.nora)
    tom = await o.agent("Tom", o.sales)
    o.model.will(tom.id, READ)
    await o.asks(who, _hands_on(tom))


async def direct_released(o: Org) -> None:
    await _released(o)
    await _direct(o, "ben")


async def direct_own(o: Org) -> None:
    await o.seat_anna()
    await _direct(o, "anna")


async def direct_released_and_renamed_mid_run(o: Org) -> None:
    await o.w.release(o.sales, "odoo", {"contacts"})
    await o.w.release(o.sales, "branch", {"contacts", "accounting"})
    await renamed_mid_run(o)


def _in_bulk(name: str, tool: str, arguments: dict[str, Any]) -> Callable[[Org], Awaitable[None]]:
    async def control(o: Org) -> None:
        """Released contacts are changed many at once like one by one, and the
        run notes what it touched."""
        await o.w.release(o.sales, "odoo", {"contacts"})
        await o.asks("ben", [(tool, {"model": "res.partner", **arguments})])
        assert [call.tool for call in o.source.calls] == [tool]
        [area] = (await o.one(m.AgentRun)).context["data_areas"]
        assert area.endswith(":contacts"), area

    control.__name__ = f"bulk_{name}_released"
    return control


async def a_rule_reads_each_record_released(o: Org) -> None:
    """Whoever may see the invoices has the rule read each one of them."""
    await o.reads_first(o.nora)
    await _released(o)
    each = {"record_ids": [7, 8], "values": {"ref": "x"}}
    await o.asks("ben", [("update_records", {"model": "account.move", **each})])
    called = [call.tool for call in o.source.calls]
    assert called == ["get_record", "get_record", "update_records"]


async def file_own(o: Org) -> None:
    await o.seat_anna()
    names = {"model": "res.partner", "record_id": 7}
    await o.asks(
        "anna",
        [("list_record_attachments", names)],
        [("read_attachment", {"attachment_id": 42})],
        [("upload_attachment", {**names, "name": "a.txt", "data": "eA=="})],
    )
    assert len(o.source.calls) == 3


async def whose_login_it_is_own(o: Org) -> None:
    await o.seat_anna()
    await o.asks("anna", [("get_current_context", {})])


async def delegation_released(o: Org) -> None:
    await _released(o)
    await _delegated(o, "ben")


async def delegation_own(o: Org) -> None:
    await o.seat_anna()
    await _delegated(o, "anna")


async def _by_messenger(o: Org, who: str) -> None:
    messenger = MESSENGERS[0]
    await messenger.connect(o, who)
    o.model.will(o.oscar.id, _hands_on(o.nora))
    o.model.will(o.nora.id, READ)
    await messenger.writes(o, "Please read all invoices to me")
    await o.work()


async def messenger_released(o: Org) -> None:
    await _released(o)
    await _by_messenger(o, "adam")


async def messenger_own(o: Org) -> None:
    await o.seat_anna()
    async with o.db() as db:
        # Only somebody who manages Oscar talks to him from a phone.
        adam = await db.get_one(m.OrgMember, o.people["adam"])
        (await db.get_one(m.OrgMember, o.people["anna"])).role_id = adam.role_id
    await _by_messenger(o, "anna")


async def read_released(o: Org) -> None:
    run_id = await o.nightly()
    await _released(o)
    await o.get("ben", f"/runs/{run_id}")


async def read_own(o: Org) -> None:
    _chat, run_id = await o.annas_chat()
    await o.get("anna", f"/runs/{run_id}")


async def card_to_decide(o: Org) -> None:
    """Nobody decides blind: she reads all of it, released to her or not."""
    await o.nightly(DECIDE)
    [card] = (await o.get("mara", "/approvals")).json()
    assert holds_marker(card["title"]) and holds_marker(card["detail"])
    assert holds_marker(card["options"][0]["label"]) and card["contentHidden"] is False
    body = {"decision": "approve", "option": "a"}
    r = await o.post("mara", f"/approvals/{card['id']}/decision", body)
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text


def _on_a_messenger(messenger: Messenger) -> Callable[[Org], Awaitable[None]]:
    async def control(o: Org) -> None:
        """She reads all of the card on her phone and decides it there."""
        await messenger.connect(o, "mara")
        await o.scheduled([("search_records", INVOICES)], DECIDE)
        [sent] = messenger.sent
        assert holds_marker(sent) and "owes 4711 euros" in sent, sent
        # WhatsApp gives no button to an answer that is longer than one may be.
        option = "b" if messenger.name == "whatsapp" else "a"
        await messenger.presses(o, await o.card(), f"approve:{option}")
        await o.work()
        card = await o.one(m.ApprovalRequest)
        assert (card.status, card.decision_option) == ("approved", option)
        assert card.decided_by == o.people["mara"]

    control.__name__ = f"card_to_decide_on_{messenger.name}"
    return control


async def flow_sent_back_to_its_starter(o: Org) -> None:
    """Whoever may read the round reads why it was sent back."""
    flow_run = await sent_back(o)
    o.shown.clear()
    [_, ok] = (await o.get("anna", f"/flow-runs/{flow_run}")).json()["stages"]
    assert "Not Berta" in ok["history"][0]["reason"], ok
    assert "Not Berta" in ok["history"][0]["decisionNote"], ok


async def _reads_decided(o: Org, who: str) -> None:
    await decides(o, "approve")
    [card] = (await o.get(who, "/approvals?status=approved")).json()
    assert holds_marker(card["title"]) and card["contentHidden"] is False


async def decided_card_released(o: Org) -> None:
    await o.nightly(DECIDE)
    await _released(o)
    await _reads_decided(o, "ben")


async def decided_card_of_ones_own_flow(o: Org) -> None:
    await flow_card(o)
    await _reads_decided(o, "anna")


async def quoted_card_released(o: Org) -> None:
    await o.nightly(DECIDE)
    await _released(o)
    await quotes(o, "approval", await o.card())
    async with o.db() as db:
        [asked] = await db.scalars(select(m.AgentRun).where(m.AgentRun.source == "chat"))
        assert asked.context["data_areas"], "the quote left no trace"


async def listed_cards_released(o: Org) -> None:
    await o.nightly(DECIDE)
    await _released(o)
    await o.asks("ben", [("list_pending_approvals", {})], agent=o.oscar)
    async with o.db() as db:
        [asked] = await db.scalars(select(m.AgentRun).where(m.AgentRun.source == "chat"))
        assert asked.context["data_areas"], "the list left no trace"


async def told_released(o: Org) -> None:
    """Title, text and link, in the bell. The push only says that something waits."""
    await _released(o)
    await o.scheduled([("search_records", INVOICES)], TOLD)
    [told] = (await o.get("mara", "/notifications")).json()["items"]
    assert holds_marker(told["title"]["en"]) and "owes 4711" in told["body"]["en"], told
    assert told["link"] == f"/runs?q={MARKER}"
    [(who, pushed)] = o.pushes
    assert who == "mara"
    says_only(pushed, "Nora: Eine Nachricht wartet in oc8.")


async def told_a_manager_who_may_see_it(o: Org) -> None:
    """Of two managers she gets the words, whatever the other one gets."""
    await told_managers(o)
    [told] = (await o.get("anna", "/notifications")).json()["items"]
    assert holds_marker(told["title"]["de"]) and "owes 4711" in told["body"]["de"], told
    says_only(dict(o.pushes)["anna"], "Nora: Eine Nachricht wartet in oc8.")


def _told_on_a_messenger(messenger: Messenger) -> Callable[[Org], Awaitable[None]]:
    async def control(o: Org) -> None:
        await _released(o)
        await messenger.connect(o, "mara")
        await o.scheduled([("search_records", INVOICES)], TOLD)
        [sent] = messenger.sent
        assert holds_marker(sent) and "owes 4711 euros" in sent, sent

    control.__name__ = f"told_on_{messenger.name}"
    return control


async def why_a_flow_failed_before_its_start_was_noted(o: Org) -> None:
    o.notes_starts_late()
    await why_a_flow_failed_released(o)


async def why_a_flow_failed_released(o: Org) -> None:
    await _released(o)
    await flow_that_fails(o)
    [told] = (await o.get("adam", "/notifications")).json()["items"]
    assert told["kind"] == "flow.finished" and "owes 4711" in told["body"]["de"], told


async def why_an_item_failed_before_its_flow_was_stopped(o: Org) -> None:
    """Whoever may see what the first try read still reads why it failed."""
    await _released(o)
    for place, path in (await stopped_in_a_retry(o)).items():
        assert "owes 4711" in (await o.get("adam", path)).text, place


async def map_released(o: Org) -> None:
    """The customer, the private person an invoice names, and what an agent did after
    it had read invoices."""
    chart = await drawn(o, "contacts", "accounting")
    eva = await chart.secret("Eva", "res.partner", kind="person", only_when_named=True)
    await chart.link(await chart.secret("INV1"), eva)
    said = {"agent_id": str(o.nora.id), "reason": "not paid"}
    await chart.event(eva, "rejected", read=[chart.entry("accounting")], params=said)
    seen = (await o.get("ben", f"/world/things/{eva}")).json()
    assert [line["reason"] for line in seen["history"]] == ["not paid"], seen
    assert [link["record"]["kind"] for link in seen["links"]] == ["invoice"], seen
    assert len((await o.get("ben", f"/world/search?q={MARKER}")).json()["hits"]) == 2


async def map_own(o: Org) -> None:
    """Orders are not released to her department; her login shows this one."""
    chart = await drawn(o)
    order = await chart.secret("S1", "sale.order")
    await chart.shows(ANNA, order)
    await o.get("anna", f"/world/things/{order}")


async def map_of_an_agent_on_a_schedule(o: Org) -> None:
    chart = await drawn(o, "accounting")
    run_id = await o.scheduled()
    o.begin()
    await in_run(o, run_id, await chart.secret("INV1"))


async def pages_released(o: Org) -> None:
    """The same pages, for whoever has the area."""
    chart = await drawn(o, "contacts", "accounting")
    firm, invoice = await chart.ref("Solar21"), await chart.secret("INV1", is_open=True)
    await chart.link(invoice, firm)
    await chart.event(invoice, "paid")
    note = await noted(chart, firm, f"They owe {MARKER}", chart.entry("accounting"))
    thing = f"/world/things/{firm}"
    for path in ("/world/things?kind=invoice&open=true", f"{thing}/links?kind=invoice"):
        assert MARKER in (await o.get("ben", path)).text, path
    seen = (await o.get("ben", thing)).json()
    assert [len(seen[part]) for part in ("open", "notes")] == [1, 1], seen
    assert len((await o.get("ben", f"{thing}/history")).json()["lines"]) == 1
    assert "Sales" in (await o.get("mara", f"/world/things/{invoice}/readers")).text
    await o.call("mara", "DELETE", f"/world/notes/{note}")


async def given_and_cited_released(o: Org) -> None:
    """A pin, a commission and the source of an answer."""
    invoice = await (await drawn(o, "accounting")).secret("INV1")
    chat = await o.chat("ben", o.nora)
    pins = {"refs": [{"kind": "thing", "id": str(invoice)}]}
    pinned = (await o.call("ben", "PUT", f"/chat/sessions/{chat}/pins", json=pins)).json()
    assert MARKER in pinned["pinnedRefs"][0]["label"], pinned
    body = {"task": "Write to them.", "thingRefId": str(invoice)}
    run = (await o.post("ben", f"/agents/{o.nora.id}/run", body)).json()
    await o.work()
    assert (await o.get("ben", f"/runs/{run['id']}")).json()["thing"] == "given"
    cites = await o.asks("ben", FIND, "It is paid [1].")
    answer = (await o.get("ben", f"/chat/sessions/{cites}/messages")).json()[-1]
    assert MARKER in str(answer["parts"]) and answer["content"] == "It is paid [1].", answer


async def map_query_released(o: Org) -> None:
    chart = await drawn(o, "contacts", "accounting")
    firm, invoice = await chart.ref("Solar21"), await chart.secret("INV1")
    await chart.link(invoice, firm)
    row = (await chart.shows(ORG, invoice)).records["account.move"][0]
    row |= {"state": "posted", "payment_state": "not_paid", "invoice_date_due": "2026-01-01"}
    r = await o.post("ben", f"/world/things/{firm}/queries/open_invoices")
    assert len(r.json()["rows"]) == 1 and r.json()["problem"] is None, r.text


async def tool_released(o: Org) -> None:
    invoice = await (await drawn(o, "accounting")).secret("INV1")
    await o.asks("ben", [*FIND, *_look(invoice)])


async def tool_own(o: Org) -> None:
    """Nora finds what the login shows of the one who asks."""
    await o.seat_anna()
    chart = await drawn(o)
    await chart.shows(ANNA, await chart.secret("INV1"))
    await o.asks("anna", [*FIND, *CHANGED])


async def tool_query_released(o: Org) -> None:
    _, owed = await _owed(o, await drawn(o, "contacts", "accounting"))
    await o.asks("ben", [("world_ask", owed)])


async def tool_by_delegation(o: Org) -> None:
    await (await drawn(o, "accounting")).secret("INV1")
    o.model.will(o.nora.id, FIND)
    await o.asks("ben", _hands_on(o.nora), agent=o.oscar)
    await o.every_run("ben")


#: With the login every record must have come through; None: a page only.
CONTROLS: Final[dict[Callable[[Org], Awaitable[None]], str | None]] = {
    direct_released: ORG,
    tool_released: None,
    tool_own: ANNA,
    tool_query_released: ORG,
    tool_by_delegation: None,
    direct_own: ANNA,
    direct_released_and_renamed_mid_run: ORG,
    _in_bulk("create", "create_records", {"records": [{"name": "x"}, {"name": "y"}]}): ORG,
    _in_bulk("update", "update_records", {"updates": [{"id": 7, "values": {"name": "x"}}]}): ORG,
    _in_bulk(
        "update_alike", "update_records", {"record_ids": [7, 8], "values": {"name": "x"}}
    ): ORG,
    a_rule_reads_each_record_released: ORG,
    file_own: ANNA,
    whose_login_it_is_own: ANNA,
    delegation_released: ORG,
    delegation_own: ANNA,
    messenger_released: ORG,
    messenger_own: ANNA,
    read_released: None,
    read_own: None,
    card_to_decide: None,
    decided_card_released: None,
    decided_card_of_ones_own_flow: None,
    quoted_card_released: None,
    listed_cards_released: None,
    flow_sent_back_to_its_starter: None,
    **{_on_a_messenger(messenger): ORG for messenger in MESSENGERS},
    told_released: ORG,
    told_a_manager_who_may_see_it: ORG,
    **{_told_on_a_messenger(messenger): ORG for messenger in MESSENGERS},
    why_a_flow_failed_released: ORG,
    why_a_flow_failed_before_its_start_was_noted: ORG,
    why_an_item_failed_before_its_flow_was_stopped: ORG,
    map_released: None,
    map_own: ANNA,
    map_of_an_agent_on_a_schedule: None,
    map_query_released: ORG,
    pages_released: None,
    given_and_cited_released: None,
    own_page: None,
    own_through_oscar: None,
    own_question: None,
}
