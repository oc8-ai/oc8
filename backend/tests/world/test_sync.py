"""The map follows a system: nothing is lost, and nothing deleted by mistake."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import func, select, text

from oc8 import models as m
from oc8.agent.mcp_client import McpToolError
from oc8.world import position, sync
from oc8.world.contract import WorldDecl
from oc8.world.sync import PassResult, sync_once, sync_source
from tests.world.source import MARKER, Bridge, Call, Company
from tests.world.test_sources import call

#: Fixed: at the hour a night begins, the passes of a test would fall into two.
NOW = dt.datetime(2026, 12, 1, 9, 0, tzinfo=dt.UTC)
STEP = dt.timedelta(minutes=5)
PARTNER, LEAD, ORDER = "res.partner", "crm.lead", "sale.order"
INVOICE, TASK, PROJECT = "account.move", "project.task", "project.project"
KINDS = (PARTNER, LEAD, ORDER, INVOICE, "helpdesk.ticket", PROJECT, TASK)


def when(ago: dt.timedelta = dt.timedelta(days=1)) -> str:
    return (NOW - ago).isoformat()


def partner(id_: int, ago: dt.timedelta = dt.timedelta(days=1), **fields: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "name": f"{MARKER} {id_}",
        "display_name": f"{MARKER} {id_}",
        "is_company": True,
        "partner_share": True,
        "employee": False,
        "type": "contact",
        "active": True,
        "create_date": when(ago),
        "write_date": when(ago),
        **fields,
    }


def person(id_: int, **fields: Any) -> dict[str, Any]:
    return partner(id_, **{"is_company": False, **fields})


def thing(id_: int, ago: dt.timedelta = dt.timedelta(days=1), **fields: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "name": f"{MARKER} T{id_}",
        "display_name": f"{MARKER} T{id_}",
        "active": True,
        "create_date": when(ago),
        "write_date": when(ago),
        **fields,
    }


def invoice(id_: int, to: int, **fields: Any) -> dict[str, Any]:
    fields = {
        "move_type": "out_invoice",
        "state": "posted",
        "payment_state": "not_paid",
        "partner_id": [to, f"{MARKER} linked"],
        **fields,
    }
    return thing(id_, **fields)


def task(id_: int, **fields: Any) -> dict[str, Any]:
    return thing(id_, **{"project_id": [1, "P"], "state": "01_in_progress", **fields})


class Erp:
    """The system, the map, and a clock that goes on by itself."""

    def __init__(self, acme: Company, bridge: Bridge) -> None:
        self.acme, self.bridge, self.clock = acme, bridge, NOW
        bridge.searches = True
        bridge.records = {kind: [] for kind in KINDS}
        self.id: uuid.UUID

    async def on(self) -> Erp:
        self.id = await self.acme.on(state="filling")
        async with self.acme.app_session(self.acme.tenant) as db:
            await db.execute(text("DELETE FROM world_ref"))
            await db.execute(text("DELETE FROM world_cursor"))
        return self

    def there(self, kind: str, id_: int) -> dict[str, Any]:
        return next(row for row in self.bridge.records[kind] if row["id"] == id_)

    def change(self, kind: str, id_: int, **fields: Any) -> None:
        self.there(kind, id_).update({"write_date": self.clock.isoformat(), **fields})

    def drop(self, kind: str, *ids: int) -> None:
        self.bridge.records[kind] = [r for r in self.bridge.records[kind] if r["id"] not in ids]

    async def once(self, entity: str | None = None) -> PassResult:
        now, self.clock = self.clock, self.clock + STEP
        if entity is not None:
            return await sync_once(self.id, entity, tenant_id=self.acme.tenant, now=now)
        return await sync_source(self.id, tenant_id=self.acme.tenant, now=now)

    async def quiet(self, *, most: int = 60) -> PassResult:
        """Passes until one finds nothing left to fill or to list."""
        total = PassResult()
        for _ in range(most):
            done = await self.once()
            total.new += done.new
            total.removed += done.removed
            total.problem = done.problem
            source = await self.acme.source(self.id)
            assert source is not None
            if source.state not in sync.RUNNING:
                return total
            if source.state == "live" and done.pages < sync.PASS_PAGES and not await self.busy():
                return total
        raise AssertionError("the map is not filled")

    async def busy(self) -> bool:
        """Whether the night's work of a kind is not begun, or not done."""
        tokens = [c.token or {} for c in (await self.cursors()).values()]
        parts = [t[part] for t in tokens if "live" in t for part in ("open", "list") if t.get(part)]
        refused = any(t.get("refused") for t in tokens)
        nights = {part.get("night") for part in parts}
        return any(part.get("busy") for part in parts) or (len(nights) > 1 and not refused)

    async def night(self) -> PassResult:
        self.clock += dt.timedelta(days=1)
        done = await self.quiet()
        if (await self.source()).state in sync.RUNNING:
            # What waits for every kind to be listed.
            done.removed += (await self.once()).removed
        return done

    def listing(self, call: Call | None = None) -> bool:
        """Whether a call (the last) asks for a page of the nightly list."""
        asked = (call or self.bridge.calls[-1]).arguments
        by_id = any(c[:2] == ["id", "in"] for c in asked["domain"] if isinstance(c, list))
        return set(asked["fields"]) <= {"id", "write_date"} and asked["limit"] > 1 and not by_id

    def by_id(self) -> list[Call]:
        return [
            call
            for call in self.bridge.calls
            if any(c[:2] == ["id", "in"] for c in call.arguments["domain"] if isinstance(c, list))
        ]

    async def cursors(self) -> dict[str, m.WorldCursor]:
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.scalars(select(m.WorldCursor).where(m.WorldCursor.source_id == self.id))
            return {row.entity: row for row in rows}

    async def refs(self, entity: str = PARTNER, source: uuid.UUID | None = None) -> dict[int, Any]:
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.scalars(
                select(m.WorldRef).where(
                    m.WorldRef.entity == entity, m.WorldRef.source_id == (source or self.id)
                )
            )
            return {int(row.record_id): row for row in rows}

    async def events(self, *, all_: bool = False) -> list[tuple[str, str, str]]:
        """Entity, record and what happened; without that it was created."""
        async with self.acme.app_session(self.acme.tenant) as db:
            rows = await db.execute(
                select(m.WorldRef.entity, m.WorldRef.record_id, m.WorldEvent.what)
                .join(m.WorldRef, m.WorldRef.id == m.WorldEvent.ref_id)
                .order_by(m.WorldEvent.happened_at, m.WorldEvent.id)
            )
            return [row for row in rows.tuples() if all_ or row[2] != "created"]

    async def source(self) -> m.WorldSource:
        found = await self.acme.source(self.id)
        assert found is not None
        return found

    async def patch(self, **body: Any) -> Any:
        return await call(self.acme, "PATCH", f"/{self.id}", **body)


@pytest.fixture
async def erp(acme: Company, bridge: Bridge) -> Erp:
    return await Erp(acme, bridge).on()


# ------------------------------------------------------------ new and changed


async def test_the_first_fill_takes_everything_and_becomes_live(erp: Erp) -> None:
    old = dt.timedelta(days=400)
    erp.bridge.records[PARTNER] = [
        *(partner(n, dt.timedelta(days=n)) for n in range(1, 261)),
        partner(900, old),
    ]
    erp.bridge.records[ORDER] = [thing(1, old, state="draft"), thing(2, old, state="sale")]
    await erp.quiet()
    assert set(await erp.refs()) == {*range(1, 261), 900}
    assert set(await erp.refs(ORDER)) == {1, 2}
    source = await erp.source()
    assert (source.state, source.problem) == ("live", None)
    assert {c.phase for c in (await erp.cursors()).values()} == {"live"}
    assert all(c.last_ok_at for c in (await erp.cursors()).values())
    # Only that they were created, and not of those from before the oldest kept.
    assert {what for _, _, what in await erp.events(all_=True)} == {"created"}


async def test_open_and_recent_records_come_first(erp: Erp) -> None:
    old = dt.timedelta(days=200)
    erp.bridge.records[ORDER] = [
        *(thing(n, old, state="sale") for n in range(1, 101)),
        thing(500, old, state="draft"),
        thing(501, state="sale"),
    ]
    order: list[int] = []

    def seen(call: Call, page: list[dict[str, Any]]) -> None:
        if call.arguments["model"] == ORDER and call.arguments["limit"] > 1:
            order.extend(row["id"] for row in page)

    erp.bridge.race = seen
    await erp.quiet()
    first = [id_ for id_ in order if id_ != 501]
    assert first[0] == 500 and 501 in order[:3]


@pytest.mark.parametrize("changed_meanwhile", [False, True])
async def test_the_progress_counts_a_record_once(
    erp: Erp, changed_meanwhile: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that is open and old is read with the recent ones and again with the others,
    and many of one second once more by their ids."""
    monkeypatch.setattr(sync, "PASS_PAGES", 3)
    monkeypatch.setattr(position, "MOST_SKIPPED_PAGES", 1)
    old = dt.timedelta(days=200)
    erp.bridge.records[ORDER] = [
        *(thing(n, old, state="draft") for n in range(1, 251)),
        *(thing(n, old + dt.timedelta(days=n), state="sale") for n in range(251, 401)),
        *(thing(n, state="sale") for n in range(401, 451)),
    ]
    done = []
    for n in range(60):
        await erp.once(ORDER)
        cursor = (await erp.cursors())[ORDER]
        assert cursor.total is not None and cursor.done <= cursor.total
        done.append(cursor.done)
        if cursor.phase == "live":
            break
        if changed_meanwhile and n == 4:
            erp.change(ORDER, 400, state="draft")
    assert cursor.phase == "live"
    missed = int(changed_meanwhile)
    assert 450 - missed <= cursor.done == cursor.total <= 450
    assert len({*done}) > 3
    # A field is back: everything is read again, and counted from the start.
    async with erp.acme.app_session(erp.acme.tenant) as db:
        row = await db.get_one(m.WorldCursor, cursor.id)
        row.token, row.phase = {**(row.token or {}), "fill": None}, "recent"
    for _ in range(60):
        await erp.once(ORDER)
        cursor = (await erp.cursors())[ORDER]
        assert cursor.total is not None and cursor.done <= cursor.total
        if cursor.phase == "live":
            break
    assert (cursor.phase, cursor.done, cursor.total) == ("live", 450, 450)


async def test_a_new_and_a_changed_record_are_taken(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(1), partner(2)]
    await erp.quiet()
    erp.bridge.records[PARTNER].append(partner(3, write_date=erp.clock.isoformat()))
    erp.change(PARTNER, 1, name="Solar22", city="Bonn")
    done = await erp.once()
    assert (done.new, done.changed) == (1, 1)
    refs = await erp.refs()
    assert set(refs) == {1, 2, 3}
    assert (refs[1].name, refs[1].facts["city"]) == ("Solar22", "Bonn")


async def test_a_page_brings_what_agents_did_to_its_records(erp: Erp) -> None:
    """Before the record came, and, where an event is missing, also when it comes
    again as it was."""
    source = await erp.source()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        run = m.AgentRun(tenant_id=erp.acme.tenant, agent_id=uuid.uuid4(), state="done")
        db.add(run)
        await db.flush()
        for record, target in (("1", source.target), ("2", "0" * 64)):
            db.add(
                m.WorldTouch(
                    tenant_id=erp.acme.tenant,
                    run_id=run.id,
                    connection_id=source.connection_id,
                    login_key=erp.acme.login,
                    target=target,
                    entity=ORDER,
                    record_id=record,
                    action="changed",
                )
            )
    erp.bridge.records[ORDER] = [thing(1, state="draft"), thing(2, state="draft")]
    await erp.quiet()
    # Record 2 was touched in another place.
    assert await erp.events() == [(ORDER, "1", "agent_changed")]
    async with erp.acme.app_session(erp.acme.tenant) as db:
        await db.execute(text("DELETE FROM world_event"))
    await erp.night()
    assert await erp.events() == [(ORDER, "1", "agent_changed")]


async def test_what_changes_during_the_fill_is_not_lost(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        partner(n, dt.timedelta(minutes=5000 - n)) for n in range(1, 2501)
    ]
    await erp.once()
    erp.change(PARTNER, 1, name="while filling")
    erp.bridge.records[PARTNER].append(partner(5000, write_date=erp.clock.isoformat()))
    await erp.once()
    refs = await erp.refs()
    assert refs[1].name == "while filling" and 5000 in refs
    await erp.quiet()
    refs = await erp.refs()
    assert len(refs) == 2501 and refs[1].name == "while filling"


async def test_250_records_with_one_change_time(erp: Erp) -> None:
    await erp.quiet()
    at = erp.clock.isoformat()
    erp.bridge.records[PARTNER] = [partner(n, write_date=at) for n in range(1, 251)]
    await erp.once()
    assert set(await erp.refs()) == set(range(1, 251))


async def test_a_record_that_changes_between_two_pages_hides_no_other(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        partner(n, dt.timedelta(minutes=2000 - n)) for n in range(1, 351)
    ]
    pages = 0

    def race(call: Call, page: list[dict[str, Any]]) -> None:
        nonlocal pages
        if call.arguments["model"] == PARTNER and len(page) == 100:
            pages += 1
            if pages == 2:
                page[-1]["write_date"] = page[40]["write_date"] = (
                    erp.clock + dt.timedelta(seconds=1)
                ).isoformat()

    erp.bridge.race = race
    # Only what the fill takes itself: the list would find what it skipped.
    await erp.once()
    assert pages >= 2
    assert set(await erp.refs()) == set(range(1, 351))


async def test_a_change_stored_late_is_looked_back_at(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(1)]
    await erp.quiet()
    erp.change(PARTNER, 1)
    await erp.once()
    late = erp.clock - STEP - dt.timedelta(seconds=100)
    erp.bridge.records[PARTNER].append(partner(2, write_date=late.isoformat()))
    await erp.once()
    assert set(await erp.refs()) == {1, 2}


async def test_it_goes_on_where_it_was_stopped(erp: Erp, monkeypatch: pytest.MonkeyPatch) -> None:
    erp.bridge.records[PARTNER] = [
        partner(n, dt.timedelta(minutes=5000 - n)) for n in range(1, 801)
    ]
    write, pages = sync.write, 0

    async def dies(*args: Any, **kwargs: Any) -> Any:
        nonlocal pages
        written = await write(*args, **kwargs)
        pages += bool(written.new)
        if pages == 4:
            raise asyncio.CancelledError
        return written

    monkeypatch.setattr(sync, "write", dies)
    with pytest.raises(asyncio.CancelledError):
        await erp.once()
    # Three that `live` looked back at, and two whole pages; not the one it died in.
    assert len(await erp.refs()) == 203
    monkeypatch.setattr(sync, "write", write)
    # Until the claim runs out it is taken for running.
    assert (await erp.once()).pages == 0
    erp.clock += sync.CLAIM
    erp.bridge.calls.clear()
    await erp.once()
    assert len(await erp.refs()) == 800


async def test_it_goes_on_filling_when_a_night_begins(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        partner(n, dt.timedelta(minutes=5000 - n)) for n in range(1, 2501)
    ]
    erp.clock = NOW.replace(hour=1, minute=56)
    await erp.once()
    there = len(await erp.refs())
    assert 0 < there < 2500
    # The night's work of the other kinds takes some of the pages, not all.
    await erp.once()
    assert len(await erp.refs()) > there
    await erp.quiet()
    assert len(await erp.refs()) == 2500


async def test_two_workers_fetch_once(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(1)]
    now = erp.clock
    done = await asyncio.gather(
        *(sync_source(erp.id, tenant_id=erp.acme.tenant, now=now) for _ in range(3))
    )
    assert sorted(bool(one.pages) for one in done) == [False, False, True]
    assert len(await erp.refs()) == 1


async def test_a_pass_has_twenty_pages(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(n) for n in range(1, 4001)]
    assert (await erp.once()).pages == sync.PASS_PAGES
    assert len(erp.bridge.calls) == sync.PASS_PAGES


async def test_one_kind_alone(erp: Erp) -> None:
    erp.bridge.records[PARTNER], erp.bridge.records[ORDER] = [partner(1)], [thing(1)]
    await erp.once(ORDER)
    assert await erp.refs(ORDER) and not await erp.refs()


# ------------------------------------------------------------ gone or archived


async def fill(erp: Erp, count: int = 20) -> None:
    erp.bridge.records[PARTNER] = [partner(n) for n in range(1, count + 1)]
    await erp.quiet()
    assert len(await erp.refs()) == count


async def test_a_deleted_record_goes_with_the_nightly_list(erp: Erp) -> None:
    await fill(erp)
    erp.drop(PARTNER, 4, 5)
    await erp.once()
    assert len(await erp.refs()) == 20
    assert (await erp.night()).removed == 2
    assert set(await erp.refs()) == set(range(1, 21)) - {4, 5}


async def test_an_archived_record_stays_and_is_marked(erp: Erp) -> None:
    await fill(erp)
    erp.change(PARTNER, 3, active=False)
    await erp.once()
    await erp.night()
    refs = await erp.refs()
    assert len(refs) == 20 and refs[3].archived


async def test_nothing_is_deleted_when_the_login_expires(erp: Erp) -> None:
    async with erp.acme.app_session(erp.acme.tenant) as db:
        (await db.get_one(m.OrgMember, erp.acme.admin)).last_token_role = "org_admin"
    await fill(erp)
    erp.drop(PARTNER, 4)
    erp.clock += dt.timedelta(days=1)

    def expire(call: Call, page: list[dict[str, Any]]) -> None:
        if erp.listing(call):
            erp.bridge.login_problem = "auth"

    erp.bridge.race = expire
    for _ in range(4):
        await erp.once()
    source = await erp.source()
    assert (source.state, source.problem) == ("failed", "login_refused")
    assert len(await erp.refs()) == 20
    async with erp.acme.app_session(erp.acme.tenant) as db:
        told = (await db.scalars(select(m.MemberNotification))).all()
    assert [(one.kind, one.member_id) for one in told] == [("world.source_stopped", erp.acme.admin)]


@pytest.mark.parametrize("lie", ["half", "count", "twice", "empty"])
async def test_a_list_that_is_not_whole_deletes_nothing(erp: Erp, lie: str) -> None:
    await fill(erp, 260)
    erp.clock += dt.timedelta(days=1)

    def lies(answer: dict[str, Any]) -> Any:
        rows = answer["records"]
        if rows and erp.listing():
            if lie == "half":
                answer["records"] = rows[: len(rows) // 2]
                answer["total"] = len(answer["records"])
            elif lie == "count":
                answer["total"] = 50
            elif lie == "twice":
                answer["records"] = [*rows[:-1], rows[0]]
            else:
                answer |= {"records": [], "total": 0}
        return answer

    erp.bridge.changes = lies
    for _ in range(8):
        assert (await erp.once()).removed == 0
    assert len(await erp.refs()) == 260
    # Nor is anybody asked about records that are there.
    assert (await erp.source()).state == "live"


@pytest.mark.parametrize("why", ["closed", "away", "silent"])
async def test_a_problem_deletes_and_closes_nothing(erp: Erp, why: str) -> None:
    await fill(erp)
    before = await erp.source()
    updated = (await erp.cursors())[PARTNER].last_ok_at
    erp.clock += dt.timedelta(days=1)
    if why == "closed":
        del erp.bridge.records[PARTNER]
    elif why == "away":
        erp.bridge.login_problem = "unreachable"
    else:
        erp.bridge.fails = TimeoutError()
    for _ in range(4):
        await erp.once()
    assert len(await erp.refs()) == 20
    source = await erp.source()
    assert source.state == before.state
    if why != "closed":
        assert source.problem in ("unreachable", "no_answer", "busy")
    # The time of the last update stays what it was.
    assert (await erp.cursors())[PARTNER].last_ok_at == updated


async def test_many_missing_records_are_asked_about(erp: Erp) -> None:
    await fill(erp)
    erp.drop(PARTNER, *range(1, 7))
    done = await erp.night()
    assert (done.problem, done.removed) == ("many_gone", 0)
    assert (await erp.source()).state == "failed"
    # Not from this moment on either.
    assert (await erp.once()).pages == 0
    # One of them is there again, and another is gone since.
    erp.bridge.records[PARTNER].insert(0, partner(6))
    erp.drop(PARTNER, 9)
    answer = await erp.patch(confirmGone=True)
    assert answer.status_code == 200, answer.text
    assert answer.json()["problem"] is None
    assert (await erp.patch(confirmGone=True)).json()["detail"]["code"] == "already_answered"
    assert (await erp.quiet()).removed == 5
    assert set(await erp.refs()) == set(range(6, 21))
    assert (await erp.source()).state == "live"
    # The next night takes the other.
    assert (await erp.night()).removed == 1
    async with erp.acme.app_session(erp.acme.tenant) as db:
        said = (
            await db.scalars(select(m.AuditEvent.action).where(m.AuditEvent.category == "world"))
        ).all()
    assert "world.source_gone_confirmed" in said


async def test_going_on_lists_again_without_deleting(erp: Erp) -> None:
    await fill(erp)
    erp.drop(PARTNER, *range(1, 9))
    await erp.night()
    assert (await erp.patch(paused=False)).status_code == 200
    assert (await erp.quiet()).removed == 0
    assert len(await erp.refs()) == 20
    assert ((await erp.source()).state, (await erp.source()).problem) == ("live", None)
    # Still missing: asked again, not taken for answered.
    assert (await erp.night()).problem == "many_gone"
    assert len(await erp.refs()) == 20


async def test_without_the_question_nobody_can_confirm(erp: Erp) -> None:
    await fill(erp)
    answer = await erp.patch(confirmGone=True)
    assert answer.status_code == 409


async def test_a_record_made_while_the_list_is_read_stays(erp: Erp) -> None:
    await fill(erp, 250)
    erp.clock += dt.timedelta(days=1)
    made = False

    def race(call: Call, page: list[dict[str, Any]]) -> None:
        nonlocal made
        if erp.listing(call) and len(page) > 1 and not made:
            made = True
            erp.bridge.records[PARTNER].append(partner(999, write_date=erp.clock.isoformat()))

    erp.bridge.race = race
    assert (await erp.quiet()).removed == 0
    await erp.once()
    assert made and set(await erp.refs()) == {*range(1, 251), 999}


async def test_a_record_the_changes_never_showed_is_found_by_the_list(erp: Erp) -> None:
    await fill(erp)
    erp.bridge.records[PARTNER] += [
        partner(50, dt.timedelta(days=30)),
        partner(51, write_date=False),
    ]
    await erp.once()
    assert len(await erp.refs()) == 20
    await erp.night()
    assert {50, 51} <= set(await erp.refs())


async def test_a_status_that_changes_without_a_time_is_read_at_night(erp: Erp) -> None:
    erp.bridge.records[INVOICE] = [
        invoice(1, 7),
        invoice(2, 7),
        # `live` looks back from the newest, which is read every time.
        invoice(3, 7, write_date=when(dt.timedelta(hours=1))),
    ]
    await erp.quiet()
    # Neither has a new change time, and the first is not among the open ones now.
    erp.there(INVOICE, 1)["payment_state"] = "paid"
    erp.there(INVOICE, 2)["payment_state"] = "partial"
    await erp.once()
    assert (await erp.refs(INVOICE))[1].is_open
    await erp.night()
    refs = await erp.refs(INVOICE)
    assert (refs[1].is_open, refs[2].is_open) == (False, True)
    assert refs[2].facts["payment_state"] == "partial"
    assert await erp.events() == [(INVOICE, "1", "paid")]


async def test_one_that_is_there_when_asked_for_stays(erp: Erp) -> None:
    await fill(erp)
    away = erp.there(PARTNER, 4)
    erp.clock += dt.timedelta(days=1)

    async def hide() -> None:
        """Two lists that agree, and a record that is there all the same."""
        asked = erp.bridge.calls[-1].arguments
        listing = erp.listing() or (asked["order"], asked["limit"]) == ("id", 1)
        erp.drop(PARTNER, 4)
        if not listing:
            erp.bridge.records[PARTNER].append(away)

    erp.bridge.meanwhile = hide
    assert (await erp.quiet()).removed == 0
    assert len(await erp.refs()) == 20


# ---------------------------------------------- the night: what the changes missed


async def test_a_change_stored_minutes_late_is_found_at_night(erp: Erp) -> None:
    """A long transaction writes the time it began."""
    await fill(erp, 5)
    erp.change(PARTNER, 5)
    await erp.once()
    late = erp.clock - STEP - dt.timedelta(minutes=4)
    erp.there(PARTNER, 1).update(name="Solar22", write_date=late.isoformat())
    await erp.once()
    assert (await erp.refs())[1].name != "Solar22"
    await erp.night()
    assert (await erp.refs())[1].name == "Solar22"


async def test_a_clock_set_back_there_hides_no_change(erp: Erp) -> None:
    await fill(erp, 5)
    erp.there(PARTNER, 1).update(name="Solar22", write_date=when(dt.timedelta(days=2)))
    await erp.night()
    ref = (await erp.refs())[1]
    assert (ref.name, ref.changed_there) == ("Solar22", NOW - dt.timedelta(days=2))


async def test_a_clock_set_back_here_hides_no_change(erp: Erp) -> None:
    erp.clock += dt.timedelta(hours=1)
    await fill(erp, 5)
    erp.clock = NOW
    await erp.patch(paused=True)
    await erp.patch(paused=False)
    erp.change(PARTNER, 1, name="Solar22")
    await erp.once()
    assert (await erp.refs())[1].name == "Solar22"


async def test_a_restored_backup_is_followed_within_a_night(erp: Erp) -> None:
    erp.bridge.records[ORDER] = [thing(1, state="sale"), thing(2, state="sale")]
    await erp.quiet()
    before = dict(erp.there(ORDER, 1))
    erp.change(ORDER, 1, state="cancel")
    await erp.once()
    assert (await erp.refs(ORDER))[1].status == "cancel"
    # Never open, neither here nor there: only the list compares it.
    erp.there(ORDER, 1).update(before)
    await erp.night()
    ref = (await erp.refs(ORDER))[1]
    assert ref.status == "sale"
    assert ref.changed_there == dt.datetime.fromisoformat(before["write_date"])


async def test_a_night_without_changes_fetches_nothing_by_id(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [*(partner(n) for n in range(1, 131)), person(500)]
    erp.bridge.records[INVOICE] = [invoice(1, 500, payment_state="paid")]
    erp.bridge.records[ORDER] = [thing(1, state="sale", write_date=False)]
    await erp.quiet()
    # Finds the order, which has no change time.
    await erp.night()
    assert await erp.refs(ORDER)
    erp.bridge.calls.clear()
    await erp.night()
    assert erp.bridge.calls and not erp.by_id()


async def test_a_private_customer_away_for_a_night_comes_back(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        person(1),
        *(partner(n) for n in range(2, 21)),
        # Newer, so that the look back does not find them.
        partner(30, dt.timedelta(hours=1)),
    ]
    erp.bridge.records[INVOICE] = [
        invoice(1, 1, payment_state="paid"),
        invoice(2, 3, write_date=when(dt.timedelta(hours=1))),
    ]
    await erp.quiet()
    away = [erp.there(PARTNER, 1), erp.there(PARTNER, 2)]
    erp.drop(PARTNER, 1, 2)
    assert (await erp.night()).removed == 2
    erp.bridge.records[PARTNER] += away
    await erp.night()
    refs = await erp.refs()
    assert {1, 2} <= set(refs)
    assert refs[1].id in {ref for _, _, ref in await link_rows(erp)}


async def test_a_private_customer_named_while_contacts_were_closed_comes(erp: Erp) -> None:
    old = dt.timedelta(days=30)
    contacts = [person(1, write_date=when(old)), person(2, write_date=when(old)), partner(3)]
    erp.bridge.records[PARTNER] = contacts
    await erp.quiet()
    assert set(await erp.refs()) == {3}
    del erp.bridge.records[PARTNER]
    erp.bridge.records[INVOICE] = [
        invoice(1, 1, payment_state="paid", write_date=erp.clock.isoformat())
    ]
    await erp.once()
    assert set(await erp.refs(INVOICE)) == {1}
    erp.clock += dt.timedelta(hours=1)
    erp.bridge.records[PARTNER] = contacts
    erp.bridge.records[INVOICE].append(invoice(2, 3, write_date=erp.clock.isoformat()))
    await erp.once()
    await erp.night()
    # The other is still nobody's.
    assert set(await erp.refs()) == {1, 3}


@pytest.mark.parametrize(
    ("gone", "of", "asks"), [(1, 4, False), (5, 5, False), (6, 6, True), (6, 100, False)]
)
async def test_a_few_records_go_without_asking(erp: Erp, gone: int, of: int, asks: bool) -> None:
    await fill(erp, of)
    erp.drop(PARTNER, *range(1, gone + 1))
    done = await erp.night()
    assert (done.problem == "many_gone") == asks
    assert len(await erp.refs()) == (of if asks else of - gone)
    assert (await erp.source()).state == ("failed" if asks else "live")


async def nobody_names(erp: Erp) -> None:
    """Ten private customers whose invoices went to somebody else."""
    erp.bridge.records[PARTNER] = [*(person(n) for n in range(1, 12)), partner(20)]
    erp.bridge.records[INVOICE] = [invoice(n, n, payment_state="paid") for n in range(1, 12)]
    erp.bridge.records[ORDER] = [thing(1, state="sale")]
    await erp.quiet()
    assert len(await erp.refs()) == 12
    for n in range(1, 11):
        erp.change(INVOICE, n, partner_id=[20, "x"])
    await erp.once()
    assert len(await erp.refs()) == 12


async def test_a_private_customer_nobody_names_any_more_goes_at_night(erp: Erp) -> None:
    await nobody_names(erp)
    done = await erp.night()
    # Far more than a fifth, and nobody is asked.
    assert (done.problem, done.removed) == (None, 10)
    assert set(await erp.refs()) == {11, 20}
    erp.bridge.calls.clear()
    assert (await erp.night()).removed == 0
    # Named again, it comes again.
    erp.change(INVOICE, 1, partner_id=[1, "x"])
    await erp.once()
    assert set(await erp.refs()) == {1, 11, 20}


async def test_a_night_that_begins_between_two_passes_only_puts_it_off(erp: Erp) -> None:
    await nobody_names(erp)
    # Two passes list for one night. The next would remove, but a new night has begun:
    # first it is listed again.
    erp.clock = NOW.replace(hour=1, minute=50) + dt.timedelta(days=2)
    assert [(await erp.once()).removed for _ in range(5)] == [0, 0, 0, 0, 10]
    assert set(await erp.refs()) == {11, 20}


async def test_after_half_a_night_no_private_customer_goes(erp: Erp) -> None:
    await nobody_names(erp)
    orders = erp.bridge.records.pop(ORDER)
    assert (await erp.night()).removed == 0
    assert len(await erp.refs()) == 12
    erp.bridge.records[ORDER] = orders
    assert (await erp.night()).removed == 10


async def test_a_long_list_comes_round_soon_and_changes_come_first(erp: Erp) -> None:
    tenant = erp.acme.tenant
    await fill(erp, 2500)
    erp.clock += dt.timedelta(days=1)
    erp.bridge.calls.clear()
    began = erp.clock
    await erp.once()
    # Found by the next look, by all kinds.
    soon = began + dt.timedelta(seconds=sync.TICK_S)
    assert all(c.next_at and c.next_at < soon for c in (await erp.cursors()).values())
    assert await sync.due_sources(tenant, soon) == [(erp.id, True)]
    # One that had to wait for a place counts like any other.
    assert await sync.due_sources(tenant, soon + STEP) == [(erp.id, False)]
    erp.clock = soon
    erp.change(PARTNER, 1, name="Solar22")
    erp.bridge.calls.clear()
    await erp.once()
    first = next(call for call in erp.bridge.calls if erp.listing(call))
    assert erp.bridge.calls.index(first) >= len(KINDS)
    assert (await erp.refs())[1].name == "Solar22"
    await erp.quiet()
    began = erp.clock
    await erp.once()
    assert all(c.next_at == began + STEP for c in (await erp.cursors()).values())


async def test_a_mass_change_comes_round_soon(erp: Erp) -> None:
    tenant = erp.acme.tenant
    await fill(erp, 2500)
    for n in range(1, 2501):
        erp.change(PARTNER, n)
    began = erp.clock
    await erp.once()
    soon = began + dt.timedelta(seconds=sync.TICK_S)
    # In a place of its own, so that no other source waits for it.
    assert await sync.due_sources(tenant, soon) == [(erp.id, True)]
    erp.change(PARTNER, 1, name="Solar22")
    passes = 0
    while (await sync.due_sources(tenant, erp.clock - STEP + sync.SOON)) == [(erp.id, True)]:
        await erp.once()
        passes += 1
    # Until the round is over; then at rest again. What changed meanwhile is of the next.
    assert 1 <= passes <= 3
    await erp.quiet()
    assert (await erp.refs())[1].name == "Solar22"


async def test_what_the_list_of_a_night_costs(erp: Erp) -> None:
    await fill(erp, 2500)
    erp.bridge.calls.clear()
    await erp.night()
    of_it = [
        call.arguments
        for call in erp.bridge.calls
        if call.arguments["model"] == PARTNER and call.arguments["order"] == "id"
    ]
    # 25 pages, and a count for at most every ten; a pass may split them.
    assert 28 <= len(of_it) <= 32


async def test_a_complete_list_is_noted(erp: Erp) -> None:
    await fill(erp)
    assert (await erp.cursors())[PARTNER].listed_at is None
    await erp.night()
    at = (await erp.cursors())[PARTNER].listed_at
    assert at is not None and erp.clock - at < dt.timedelta(hours=1)


async def test_a_list_that_never_matches_is_shown(erp: Erp) -> None:
    await fill(erp)
    lying = True

    def lies(answer: dict[str, Any]) -> Any:
        asked = erp.bridge.calls[-1].arguments
        if lying and asked["model"] == PARTNER and asked["order"] == "id" and asked["limit"] == 1:
            answer["total"] += 1
        return answer

    erp.bridge.changes = lies
    for night in range(1, 4):
        await erp.night()
        source = await erp.source()
        assert (source.state, source.problem) == ("live", "incomplete" if night == 3 else None)
    # It goes on reading, and goes on saying so.
    erp.change(PARTNER, 1, name="Solar22")
    await erp.once()
    assert (await erp.refs())[1].name == "Solar22"
    assert (await erp.source()).problem == "incomplete"
    lying = False
    await erp.night()
    assert (await erp.source()).problem is None


# ----------------------------------------------------------------- the problems


@pytest.mark.parametrize("broken", [(PARTNER,), (PARTNER, LEAD)])
async def test_a_kind_that_fails_holds_up_no_other(erp: Erp, broken: tuple[str, ...]) -> None:
    erp.bridge.records[ORDER] = [thing(1)]
    erp.bridge.records[TASK] = [task(1)]

    def race(call: Call, _: list[dict[str, Any]]) -> None:
        if call.arguments["model"] in broken:
            raise ConnectionError(MARKER)

    erp.bridge.race = race
    # With two in a row it looks as if the system were away.
    for _ in broken:
        await erp.once()
        assert (await erp.source()).problem == "unreachable"
    assert set(await erp.refs(ORDER)) == set(await erp.refs(TASK)) == {1}
    await erp.once()
    # What was read well does not wait longer for it.
    assert (await erp.cursors())[ORDER].failures == 0


async def test_a_missing_app_ends_only_its_kind(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(1)]
    del erp.bridge.records["helpdesk.ticket"]
    await erp.quiet()
    source = await erp.source()
    assert (source.state, source.problem) == ("live", None)
    assert set(await erp.refs()) == {1}


async def test_what_names_a_closed_kind_comes_all_the_same(erp: Erp) -> None:
    del erp.bridge.records[PARTNER]
    erp.bridge.records[INVOICE] = [invoice(1, 2)]
    await erp.quiet()
    assert set(await erp.refs(INVOICE)) == {1}
    assert (await erp.source()).problem is None
    # Opened later, its records come, and the invoice names one.
    erp.bridge.records[PARTNER] = [person(2)]
    erp.clock += dt.timedelta(hours=1)
    await erp.quiet()
    assert set(await erp.refs()) == {2}
    assert [ref for _, _, ref in await link_rows(erp)] == [(await erp.refs())[2].id]


async def test_no_kind_at_all_stops_the_source(erp: Erp) -> None:
    erp.bridge.records.clear()
    for _ in range(sync.CLOSED_PASSES):
        await erp.once()
        erp.clock += dt.timedelta(minutes=15)
    source = await erp.source()
    assert (source.state, source.problem) == ("failed", "kind_not_readable")


@pytest.mark.parametrize("only_the_password", [False, True])
async def test_a_login_corrected_meanwhile_is_not_stopped(
    erp: Erp, only_the_password: bool
) -> None:
    from oc8.credentials.service import update_credential

    await fill(erp)
    erp.bridge.login_problem = "auth"
    corrected = False

    async def correct() -> None:
        nonlocal corrected
        if corrected:
            return
        corrected = True
        change: dict[str, Any] = {} if only_the_password else {"name": "Corrected"}
        async with erp.acme.app_session(erp.acme.tenant) as db:
            await update_credential(
                db,
                tenant_id=erp.acme.tenant,
                credential_id=erp.acme.login,
                field_values={"password": "right"} if only_the_password else None,
                **change,
            )

    erp.bridge.meanwhile = correct
    await erp.once()
    assert corrected
    assert (await erp.source()).state == "live"
    erp.bridge.login_problem = None
    # At once, without waiting for the next turn.
    erp.clock -= STEP
    assert (await erp.once()).pages > 0
    assert (await erp.source()).problem is None


async def test_an_unreachable_system_is_tried_ever_less_often(erp: Erp) -> None:
    await fill(erp)
    erp.bridge.login_problem = "unreachable"
    waits = []
    for _ in range(6):
        began = erp.clock
        await erp.once()
        cursor = (await erp.cursors())[PARTNER]
        assert cursor.next_at is not None
        waits.append(round((cursor.next_at - began).total_seconds() / 60))
        erp.clock = cursor.next_at
    assert waits == [1, 2, 4, 8, 15, 15]
    source = await erp.source()
    assert (source.state, source.problem) == ("live", "unreachable")
    erp.bridge.login_problem = None
    await erp.once()
    assert (await erp.source()).problem is None


async def test_paused_or_emptied_meanwhile_writes_nothing(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(n, dt.timedelta(minutes=9 * n)) for n in range(1, 9)]
    paused = False

    async def pause() -> None:
        nonlocal paused
        if not paused and len(erp.bridge.calls) > 9:
            paused = True
            assert (await erp.patch(paused=True)).status_code == 200
            before.append(len(await erp.refs()))

    before: list[int] = []
    erp.bridge.meanwhile = pause
    await erp.once()
    assert paused
    assert before == [len(await erp.refs())]
    assert (await erp.source()).state == "paused"
    assert (await erp.once()).pages == 0
    erp.bridge.meanwhile = None
    await erp.patch(paused=False)
    assert (await erp.source()).state == "filling"
    await erp.quiet()
    assert (await erp.source()).state == "live"


async def test_a_pass_from_before_a_pause_writes_nothing_after_it(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        partner(n, dt.timedelta(minutes=5000 - n)) for n in range(1, 301)
    ]
    before: list[int] = []

    async def pause_and_go_on() -> None:
        if not before and len(erp.bridge.calls) > 9:
            before.append(len(await erp.refs()))
            await erp.patch(paused=True)
            await erp.patch(paused=False)

    erp.bridge.meanwhile = pause_and_go_on
    await erp.once()
    # Somebody else may read it by now.
    assert before == [len(await erp.refs())]
    await erp.quiet()
    assert len(await erp.refs()) == 300


# ------------------------------------------------------------- links and events


async def link_rows(erp: Erp) -> list[tuple[str, str, uuid.UUID | None]]:
    async with erp.acme.app_session(erp.acme.tenant) as db:
        link = m.WorldLink
        rows = await db.execute(select(link.kind, link.to_record_id, link.to_ref_id))
        return [(kind, to, ref) for kind, to, ref in rows.tuples()]


async def test_a_private_customer_comes_with_what_names_it(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        person(1),  # nobody names it
        person(2),
        person(3),  # named only through its invoice address
        person(4, type="invoice", parent_id=[3, f"{MARKER} linked"]),
        person(5),  # has an address, which nobody names
        person(6, type="invoice", parent_id=[5, "x"]),
    ]
    erp.bridge.records[INVOICE] = [invoice(1, 2), invoice(2, 4)]
    await erp.quiet()
    await erp.night()
    assert set(await erp.refs()) == {2, 3, 4, 6}
    named = {(kind, to): ref for kind, to, ref in await link_rows(erp)}
    refs = await erp.refs()
    assert named["belongs_to", "2"] == refs[2].id
    assert named["part_of", "3"] == refs[3].id
    assert named["part_of", "5"] is None


async def test_an_address_named_later_brings_in_its_person(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [
        person(5),
        person(6, type="invoice", parent_id=[5, "x"]),
    ]
    await erp.quiet()
    assert set(await erp.refs()) == {6}
    erp.bridge.records[INVOICE].append(invoice(1, 6, write_date=erp.clock.isoformat()))
    await erp.once()
    assert set(await erp.refs()) == {5, 6}


async def test_of_a_contact_left_out_no_name_is_kept(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [partner(8, employee=True, name="Erika Geheim")]
    erp.bridge.records[LEAD] = [
        thing(1, name="Dach", display_name="Dach", partner_id=[8, "Erika Geheim"])
    ]
    await erp.quiet()
    assert not await erp.refs()
    async with erp.acme.app_session(erp.acme.tenant) as db:
        for table in ("world_ref", "world_link", "world_event", "world_key", "world_cursor"):
            stored = (await db.scalars(text(f"SELECT t::text FROM {table} t"))).all()
            assert "Erika" not in " ".join(stored)
    assert [to for _, to, _ in await link_rows(erp)] == ["8"]


async def test_an_older_answer_does_not_undo_a_newer_one(erp: Erp) -> None:
    from oc8.world.contract import WorldDecl
    from oc8.world.sources import mapped, source_of
    from oc8.world.translate import translate
    from oc8.world.write import write

    found = mapped(erp.acme.conn)
    assert found is not None
    declared, world = found
    assert isinstance(world, WorldDecl)
    for name, asked_at in (("new", NOW), ("old", NOW - dt.timedelta(seconds=1))):
        async with erp.acme.app_session(erp.acme.tenant) as db:
            source = await source_of(db, erp.acme.tenant, erp.id)
            record = {**dict.fromkeys(world.entities[PARTNER].fields, False), **partner(1)}
            t = translate(world.entities[PARTNER], {**record, "name": name})
            await write(
                db,
                source,
                [(PARTNER, t)],
                entities=world.entities,
                areas=declared.data_areas,
                filled_to={},
                asked_at=asked_at,
                now=NOW,
            )
    assert (await erp.refs())[1].name == "new"


async def test_an_answer_with_another_id_is_refused(erp: Erp) -> None:
    erp.bridge.records[PARTNER] = [person(2)]
    erp.bridge.records[INVOICE] = [invoice(1, 2)]

    def other(answer: dict[str, Any]) -> Any:
        asked = erp.bridge.calls[-1].arguments
        if asked["domain"][0][:2] == ["id", "in"]:
            answer["records"] = [{**row, "id": 77} for row in answer["records"]]
        return answer

    erp.bridge.changes = other
    done = await erp.once()
    assert done.problem == "incomplete"
    assert not await erp.refs() and not await erp.refs(INVOICE)


async def test_equal_ids_of_two_sources_are_two_records(erp: Erp) -> None:
    from tests.data_rights.rights import custom

    erp.bridge.records[PARTNER] = [partner(1)]
    erp.bridge.records[INVOICE] = [invoice(1, 1)]
    await erp.quiet()
    acme = erp.acme
    second = custom(acme.tenant)
    await acme.system(second)
    async with acme.app_session(acme.tenant) as db:
        source = m.WorldSource(
            tenant_id=acme.tenant,
            connection_id=second.id,
            system_key="odoo_mcp/second",
            target="elsewhere",
            credential_id=acme.login,
            state="live",
        )
        db.add(source)
        await db.flush()
        other = m.WorldRef(
            tenant_id=acme.tenant,
            source_id=source.id,
            entity=PARTNER,
            record_id="2",
            kind="company",
            entry="odoo_mcp/second:contacts",
            name="Other",
            changed_there=NOW,
        )
        db.add(other)
        await db.flush()
        # It names a private customer there, whose id somebody has here too.
        db.add(
            m.WorldLink(
                tenant_id=acme.tenant,
                from_ref_id=other.id,
                kind="belongs_to",
                to_entity=PARTNER,
                to_record_id="9",
            )
        )
    erp.bridge.records[PARTNER].append(person(9, write_date=erp.clock.isoformat()))
    # Names a record that only the other system has.
    erp.bridge.records[INVOICE].append(invoice(2, 2, write_date=erp.clock.isoformat()))
    await erp.once()
    refs = await erp.refs()
    named = {to: ref for _, to, ref in await link_rows(erp)}
    assert named["1"] == refs[1].id
    assert named["2"] is None
    assert set(refs) == {1}


async def test_events_are_what_changed(erp: Erp) -> None:
    erp.bridge.records[ORDER] = [thing(1, state="draft")]
    erp.bridge.records[LEAD] = [thing(n, stage_id=[1, "New"], probability=10) for n in (1, 2)]
    await erp.quiet()
    assert await erp.events() == []
    erp.change(ORDER, 1, state="sale")
    erp.change(LEAD, 1, stage_id=[2, "Won"])
    await erp.once()
    expected = [(LEAD, "1", "status_changed"), (ORDER, "1", "confirmed")]
    assert sorted(await erp.events()) == expected
    # Read again, and from one confirmed state to the other: nothing new.
    await erp.once()
    erp.change(ORDER, 1, state="done")
    await erp.once()
    assert sorted(await erp.events()) == expected
    # The stage has another name now: the leads did not move.
    erp.there(LEAD, 2)["stage_id"] = [1, "Incoming"]
    await erp.night()
    assert (await erp.refs(LEAD))[2].status == "Incoming"
    assert sorted(await erp.events()) == expected


async def test_a_field_that_is_away_for_a_while_changes_nothing(
    erp: Erp, monkeypatch: pytest.MonkeyPatch
) -> None:
    erp.bridge.records[TASK] = [task(1, state="1_done"), task(2)]
    await erp.quiet()
    erp.bridge.unknown_fields = {"state"}
    erp.change(TASK, 1, name="renamed")
    await erp.once()
    refs = await erp.refs(TASK)
    assert (refs[1].name, refs[1].facts["state"], refs[1].is_open) == ("renamed", "1_done", False)
    # Made while the field was away, and it stays unknown until it is back.
    done = [task(n, state="1_done", write_date=erp.clock.isoformat()) for n in (3, 4)]
    erp.bridge.records[TASK] += done
    await erp.once()
    assert (await erp.refs(TASK))[3].is_open is None
    # Newer than what is looked back at, so only reading all again finds those two.
    erp.bridge.records[TASK].append(task(5, write_date=erp.clock.isoformat()))
    await erp.once()
    erp.bridge.unknown_fields = set()
    monkeypatch.setattr("oc8.world.fetch.WITHOUT_OPTIONAL_FOR", dt.timedelta(0))
    await erp.quiet()
    refs = await erp.refs(TASK)
    assert {n: refs[n].is_open for n in refs} == {
        1: False,
        2: True,
        3: False,
        4: False,
        5: True,
    }
    assert await erp.events() == []
    erp.change(TASK, 2, state="1_done")
    await erp.once()
    assert await erp.events() == [(TASK, "2", "done")]


# ------------------------------------------------------------------- the runner


async def test_what_the_system_says_stays_out_of_logs_and_audit(
    erp: Erp, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    erp.bridge.records[PARTNER] = [partner(n) for n in range(1, 21)]
    await erp.quiet()
    erp.bridge.records[ORDER] = [thing(1, write_date=MARKER)]
    await erp.once()
    erp.bridge.fails = McpToolError(MARKER)
    await erp.once()
    erp.bridge.fails = None
    erp.bridge.login_problem = "auth"
    erp.clock += dt.timedelta(hours=1)
    await erp.once()
    assert (await erp.source()).state == "failed"
    assert MARKER not in caplog.text
    async with erp.acme.app_session(erp.acme.tenant) as db:
        for table in ("audit_event", "member_notification", "world_source", "world_cursor"):
            stored = (await db.scalars(text(f"SELECT t::text FROM {table} t"))).all()
            assert MARKER not in " ".join(stored)


async def test_a_slow_source_does_not_hold_up_another(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, slow, fast = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    stop, read, asked = asyncio.Event(), [], []

    async def tenants() -> list[uuid.UUID]:
        asked.append(1)
        return [tenant]

    async def due(*_: Any) -> list[tuple[uuid.UUID, bool]]:
        return [(slow, False), (fast, False)]

    async def one(source_id: uuid.UUID, **_: Any) -> PassResult:
        if source_id == slow and slow not in read:
            read.append(slow)
            await stop.wait()
        read.append(source_id)
        if read.count(fast) == 3:
            stop.set()
        return PassResult()

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    monkeypatch.setattr(sync, "due_sources", due)
    monkeypatch.setattr(sync, "sync_source", one)
    monkeypatch.setattr(sync, "TICK_S", 0.01)
    await asyncio.wait_for(sync.run_world_sync(stop), timeout=10)
    # It waited for the slow one to end, and never read it twice at once.
    assert read.count(fast) == 3 and read.count(slow) == 2


async def test_long_lists_leave_places_to_others(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant, stop = uuid.uuid4(), asyncio.Event()
    listing = {uuid.uuid4() for _ in range(20)}
    others = {uuid.uuid4() for _ in range(sync.SOURCES_AT_ONCE)}
    now: set[uuid.UUID] = set()
    read: set[uuid.UUID] = set()
    most = most_lists = 0

    async def tenants() -> list[uuid.UUID]:
        return [tenant]

    async def due(*_: Any) -> list[tuple[uuid.UUID, bool]]:
        left = others - read
        return [*((one, True) for one in listing), *((one, False) for one in left)]

    async def one(source_id: uuid.UUID, **_: Any) -> PassResult:
        nonlocal most, most_lists
        now.add(source_id)
        read.add(source_id)
        most, most_lists = max(most, len(now)), max(most_lists, len(now & listing))
        if others <= read:
            stop.set()
        # A long list does not end; the others do.
        await (stop.wait() if source_id in listing else asyncio.sleep(0.02))
        now.discard(source_id)
        return PassResult()

    monkeypatch.setattr("oc8.triggers.scheduler.list_runnable_tenant_ids", tenants)
    monkeypatch.setattr(sync, "due_sources", due)
    monkeypatch.setattr(sync, "sync_source", one)
    monkeypatch.setattr(sync, "TICK_S", 0.01)
    await asyncio.wait_for(sync.run_world_sync(stop), timeout=10)
    assert (most, most_lists) == (sync.SOURCES_AT_ONCE, sync.LISTS_AT_ONCE)


def test_what_names_a_record_through_others_is_followed() -> None:
    def kind(**fields: Any) -> dict[str, Any]:
        return {"kind": "thing", "name": "n", "changed": "c", "created": "d", **fields}

    def link(kind_: str, entity: str) -> dict[str, str]:
        return {"field": f"{entity}_id", "kind": kind_, "entity": entity}

    part = {"when": [["p", "=", True]], "kind": "thing", "field": "f", "entity": "contact"}
    world = WorldDecl.model_validate(
        {
            "list_tool": "l",
            "page": {
                **{name: name for name in ("entity", "filter", "fields", "order")},
                **{name: name for name in ("limit", "offset", "records", "total")},
                "size": 1,
                "time_format": "%Y",
            },
            "entities": {
                "company": kind(),
                "contact": kind(links=[link("works_at", "company")]),
                # Names the company itself, and is within a contact.
                "desk": kind(links=[link("belongs_to", "company")], part_of=part),
                "deal": kind(links=[link("belongs_to", "contact")]),
                "ticket": kind(links=[link("concerns", "desk")]),
                "note": kind(links=[link("belongs_to", "deal")]),
            },
        }
    )
    assert sync._naming(world, "company") == {"company", "contact", "desk", "deal", "ticket"}


async def test_only_what_is_due_and_runs_is_read(erp: Erp) -> None:
    tenant = erp.acme.tenant
    assert await sync.due_sources(tenant, erp.clock) == [(erp.id, False)]
    await erp.once()
    assert await sync.due_sources(tenant, erp.clock - STEP) == []
    assert await sync.due_sources(tenant, erp.clock + STEP) == [(erp.id, False)]
    await erp.patch(paused=True)
    assert await sync.due_sources(tenant, erp.clock + STEP) == []


async def test_what_is_older_than_24_months_is_forgotten(erp: Erp) -> None:
    from oc8.world.retention import KEPT_FOR, prune

    await fill(erp)
    count: Callable[..., Any] = lambda: select(func.count()).select_from(m.WorldEvent)  # noqa: E731
    async with erp.acme.app_session(erp.acme.tenant) as db:
        assert await db.scalar(count()) == 20
        assert await prune(db, tenant_id=erp.acme.tenant, now=NOW) == 0
        ref = (await db.scalars(select(m.WorldRef.id).limit(1))).one()
        db.add(
            m.WorldEvent(
                tenant_id=erp.acme.tenant,
                ref_id=ref,
                what="created",
                happened_at=NOW - KEPT_FOR - dt.timedelta(days=1),
                origin="old",
            )
        )
        await db.flush()
        assert await prune(db, tenant_id=erp.acme.tenant, now=NOW) == 1
        assert await db.scalar(count()) == 20


async def test_a_range_is_compared_in_the_order_of_numbers(erp: Erp) -> None:
    from oc8.world.write import compared

    await fill(erp, 120)
    at = NOW - dt.timedelta(days=1)
    listed: dict[int, dt.datetime | None] = {n: at for n in range(9, 101) if n not in (10, 99)}
    listed |= {12: at - STEP, 13: at + STEP, 14: None, 1000: at}
    async with erp.acme.app_session(erp.acme.tenant) as db:
        found = await compared(db, erp.id, PARTNER, listed, beyond=8, until=100)
        rest = await compared(db, erp.id, PARTNER, {}, beyond=118, until=None)
    assert (found.missing, found.unknown, found.differing) == ([10, 99], [1000], [12, 13])
    assert rest.missing == [119, 120]


async def test_who_names_a_record_is_one_question(erp: Erp) -> None:
    from sqlalchemy import event

    from oc8.world.write import named

    erp.bridge.records[PARTNER] = [
        person(1),
        person(2, parent_id=[1, "x"], type="invoice"),
        person(3, parent_id=[2, "x"], type="delivery"),
        person(4),
        partner(5),
    ]
    erp.bridge.records[INVOICE] = [invoice(n, 3) for n in range(1, 60)]
    await erp.quiet()
    asked: list[int] = []
    async with erp.acme.app_session(erp.acme.tenant) as db:
        connection = (await db.connection()).sync_connection

        def count(*args: Any) -> None:
            asked.append(args[1].rowcount)

        event.listen(connection, "after_cursor_execute", count)
        found = await named(db, erp.id, [(PARTNER, str(n)) for n in range(1, 6)])
    assert found == {(PARTNER, "1"), (PARTNER, "2"), (PARTNER, "3")}
    # A row for each that is named, however many name it.
    assert asked == [3]


def test_the_look_back_is_two_minutes() -> None:
    assert position.LOOK_BACK_S == 120
