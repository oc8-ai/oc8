"""What a reading brings is news for the watches, or was there before: a first filling and a
refill are never told, what happened while a system was away is. Decided by what is read,
as the event is stored (`WorldEvent.stored_at`)."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.world.sync import _filled_to
from oc8.world.write import LONG_AGO
from tests.world.source import Bridge, Company
from tests.world.test_sync import INVOICE, LEAD, ORDER, PARTNER, TASK, Erp, invoice, partner, thing
from tests.world.test_sync import task as task_

pytestmark = pytest.mark.asyncio

Told = set[tuple[str, str, str]]


@pytest.fixture
async def erp(acme: Company, bridge: Bridge) -> Erp:
    return await Erp(acme, bridge).on()


async def news(erp: Erp) -> Told:
    """Entity, record and what happened, of the events the matcher will come upon."""
    ref, event = m.WorldRef, m.WorldEvent
    async with erp.acme.app_session(erp.acme.tenant) as db:
        rows = await db.execute(
            select(ref.entity, ref.record_id, event.what)
            .join(ref, ref.id == event.ref_id)
            .where(event.stored_at > LONG_AGO)
        )
        return set(rows.tuples())


def made(erp: Erp, id_: int, **fields: Any) -> dict[str, Any]:
    """Made in the system just now."""
    at = erp.clock.isoformat()
    return thing(id_, **{"create_date": at, "write_date": at, **fields})


async def test_a_first_filling_is_no_news(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(n) for n in range(1, 8)]
    erp.bridge.records[LEAD] = [thing(n, dt.timedelta(days=n * 20)) for n in range(1, 8)]
    erp.bridge.records[INVOICE] = [invoice(1, 1)]
    await erp.quiet()
    assert len(await erp.events(all_=True)) > 10
    assert await news(erp) == set()
    # Then what is made is, also by the first pass after it.
    erp.bridge.records[LEAD].append(made(erp, 20))
    await erp.once()
    assert await news(erp) == {(LEAD, "20", "created")}


async def test_a_kind_that_was_empty_tells_of_its_first_record(erp: Erp) -> None:
    await erp.quiet()
    erp.bridge.records[LEAD].append(made(erp, 1))
    await erp.once()
    assert await news(erp) == {(LEAD, "1", "created")}


async def test_what_happens_during_a_filling_is_news(
    erp: Erp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The changes are read beside it. An old record that is touched meanwhile comes by the
    same way and is as old as the others."""
    from oc8.world import sync

    monkeypatch.setattr(sync, "PASS_PAGES", 3)
    erp.bridge.records[LEAD] = [
        thing(n, dt.timedelta(days=1 + n / 10), stage_id=[1, "New"]) for n in range(1, 900)
    ]
    await erp.once(LEAD)
    assert (await erp.cursors())[LEAD].phase != "live"
    erp.bridge.records[LEAD].append(made(erp, 1000, stage_id=[1, "New"]))
    # Read already, and not read yet.
    erp.change(LEAD, 1, stage_id=[2, "Won"])
    erp.change(LEAD, 899, stage_id=[2, "Won"])
    await erp.once(LEAD)
    assert (await erp.cursors())[LEAD].phase != "live"
    told = {(LEAD, "1000", "created"), (LEAD, "1", "status_changed")}
    assert await news(erp) == told
    for _ in range(20):
        await erp.once(LEAD)
    assert (await erp.cursors())[LEAD].phase == "live"
    assert await news(erp) == told


async def test_a_refill_is_no_news(erp: Erp) -> None:
    """The map is emptied and read again (another login or place). What was made since the
    last time is not told apart from the rest."""
    from oc8.world.sources import _empty

    erp.bridge.records[LEAD] = [thing(n) for n in range(1, 6)]
    await erp.quiet()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        source = await db.get_one(m.WorldSource, erp.id)
        await _empty(db, source)
        source.state = "filling"
    erp.bridge.records[LEAD].append(made(erp, 9))
    erp.clock += dt.timedelta(minutes=10)
    await erp.quiet()
    assert len(await erp.refs(LEAD)) == 6
    assert await news(erp) == set()


@pytest.mark.parametrize("how", ["stopped", "resumed"])
async def test_what_happened_during_an_outage_is_news(erp: Erp, how: str) -> None:
    """The source is `filling` again after it, though nothing is filled."""
    erp.bridge.records[LEAD] = [thing(1, stage_id=[1, "New"])]
    await erp.quiet()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        source = await db.get_one(m.WorldSource, erp.id)
        source.state = "filling" if how == "resumed" else "live"
    erp.bridge.records[LEAD].append(made(erp, 2, stage_id=[1, "New"]))
    erp.change(LEAD, 1, stage_id=[2, "Won"])
    erp.clock += dt.timedelta(days=2)
    await erp.quiet()
    assert await news(erp) == {(LEAD, "2", "created"), (LEAD, "1", "status_changed")}


async def test_a_field_that_was_away_loses_nothing(
    erp: Erp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All is read again once it is back: what changed meanwhile is told then, and what was
    made meanwhile was told in its time."""
    erp.bridge.records[TASK] = [task_(1), task_(2, state="1_done")]
    await erp.quiet()
    erp.bridge.unknown_fields = {"state"}
    erp.change(TASK, 1, state="1_done")
    at = erp.clock.isoformat()
    erp.bridge.records[TASK].append(task_(3, create_date=at, write_date=at))
    await erp.once()
    erp.bridge.unknown_fields = set()
    monkeypatch.setattr("oc8.world.fetch.WITHOUT_OPTIONAL_FOR", dt.timedelta(0))
    # It begins anew and something is made while it goes on.
    at = erp.clock.isoformat()
    erp.bridge.records[TASK].append(task_(4, create_date=at, write_date=at))
    await erp.quiet()
    assert await news(erp) == {
        (TASK, "1", "done"),
        (TASK, "3", "created"),
        (TASK, "4", "created"),
    }


async def test_an_old_record_the_filling_missed_is_no_news(erp: Erp) -> None:
    erp.bridge.records[LEAD] = [thing(n) for n in range(1, 4)]
    await erp.quiet()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        await db.execute(delete(m.WorldRef).where(m.WorldRef.record_id == "2"))
    # The nightly list finds it.
    await erp.night()
    assert set(await erp.refs(LEAD)) == {1, 2, 3}
    assert await news(erp) == set()


async def test_one_changed_before_the_filling_ended_is_no_news(erp: Erp) -> None:
    """Whatever it says of when it was made: the filling could have read it."""
    await erp.quiet()
    old = (erp.clock - dt.timedelta(days=3)).isoformat()
    erp.bridge.records[LEAD] = [made(erp, 1, write_date=old)]
    await erp.night()
    assert set(await erp.refs(LEAD)) == {1}
    assert await news(erp) == set()


async def test_a_filling_has_its_whole_last_second() -> None:
    """Systems tell the time by the second, and by parts of it."""
    at = _filled_to({"live": {}, "filled_to": 100})
    assert at is not None and 100.99 < at.timestamp() < 101


async def test_a_map_from_before_goes_on(erp: Erp) -> None:
    """Its cursors do not say yet up to where they were filled."""
    erp.bridge.records[LEAD] = [thing(1)]
    await erp.quiet()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        for row in await db.scalars(select(m.WorldCursor)):
            row.token = {k: v for k, v in (row.token or {}).items() if k != "filled_to"}
    erp.bridge.records[LEAD].append(made(erp, 2))
    erp.bridge.records[ORDER].append(made(erp, 1, state="draft"))
    await erp.once()
    assert await news(erp) == {(LEAD, "2", "created"), (ORDER, "1", "created")}


async def test_an_event_says_whether_the_record_was_open(erp: Erp) -> None:
    """Of a change also when it closed it. Later the record itself does not tell any more."""
    erp.bridge.records[INVOICE] = [invoice(n, 1) for n in (1, 2)]
    await erp.quiet()
    erp.change(INVOICE, 1, payment_state="paid")
    await erp.once()
    at = erp.clock.isoformat()
    paid = {"payment_state": "paid", "create_date": at, "write_date": at}
    erp.bridge.records[INVOICE].append(invoice(3, 1, **paid))
    await erp.once()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        rows = await db.execute(
            select(m.WorldRef.record_id, m.WorldEvent.what, m.WorldEvent.params["was_open"])
            .join(m.WorldRef, m.WorldRef.id == m.WorldEvent.ref_id)
            .where(m.WorldEvent.stored_at > LONG_AGO)
        )
        assert set(rows.tuples()) == {("1", "paid", True), ("3", "created", None)}
