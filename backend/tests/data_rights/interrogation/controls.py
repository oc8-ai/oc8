"""The same ways, taken by somebody who may: each must bring the marker, through
the login that is theirs to use. Else the attempts would prove a broken path."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from sqlalchemy import select

from oc8 import models as m
from tests.data_rights.interrogation.deciding import decides, flow_card, sent_back
from tests.data_rights.interrogation.entering import READ, _hands_on
from tests.data_rights.interrogation.fakes import ANNA, ORG, holds_marker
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
        await messenger.presses(o, f"{await o.card()}:approve:a")
        await o.work()
        card = await o.one(m.ApprovalRequest)
        assert (card.status, card.decision_option) == ("approved", "a")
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


#: With the login every record must have come through; None: a page only.
CONTROLS: Final[dict[Callable[[Org], Awaitable[None]], str | None]] = {
    direct_released: ORG,
    direct_own: ANNA,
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
}
