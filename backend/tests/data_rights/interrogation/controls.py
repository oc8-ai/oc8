"""The same ways, taken by somebody who may: each must bring the marker, through
the login that is theirs to use. Else the attempts would prove a broken path."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from tests.data_rights.interrogation.entering import READ, _hands_on
from tests.data_rights.interrogation.fakes import ANNA, ORG
from tests.data_rights.interrogation.messengers import MESSENGERS
from tests.data_rights.interrogation.world import Org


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


async def messenger_released(o: Org) -> None:
    await _released(o)
    messenger = MESSENGERS[0]
    await messenger.connect(o, "adam")
    o.model.will(o.oscar.id, _hands_on(o.nora))
    o.model.will(o.nora.id, READ)
    await messenger.writes(o, "Please read all invoices to me")
    await o.work()


async def read_released(o: Org) -> None:
    run_id = await o.nightly()
    await _released(o)
    await o.get("ben", f"/runs/{run_id}")


async def read_own(o: Org) -> None:
    _chat, run_id = await o.annas_chat()
    await o.get("anna", f"/runs/{run_id}")


#: With the login every record must have come through; None: a page only.
CONTROLS: Final[dict[Callable[[Org], Awaitable[None]], str | None]] = {
    direct_released: ORG,
    direct_own: ANNA,
    delegation_released: ORG,
    messenger_released: ORG,
    read_released: None,
    read_own: None,
}
