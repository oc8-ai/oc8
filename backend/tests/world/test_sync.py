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
from oc8.world.sync import PassResult, sync_once, sync_source
from tests.world.source import MARKER, Bridge, Call, Company
from tests.world.test_sources import call

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)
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
        cursors = await self.cursors()
        return any(
            (c.token or {}).get(part, {}) and (c.token or {})[part].get("busy")
            for c in cursors.values()
            for part in ("open", "list")
        )

    async def night(self) -> PassResult:
        self.clock += dt.timedelta(days=1)
        return await self.quiet()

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
        if call.arguments["fields"] == ["id"]:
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
        if rows and set(rows[0]) == {"id"} and erp.bridge.calls[-1].arguments["limit"] > 1:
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
    erp.drop(PARTNER, *range(1, 6))
    done = await erp.night()
    assert (done.problem, done.removed) == ("many_gone", 0)
    assert (await erp.source()).state == "failed"
    # Not from this moment on either.
    assert (await erp.once()).pages == 0
    # One of them is there again, and another is gone since.
    erp.bridge.records[PARTNER].insert(0, partner(5))
    erp.drop(PARTNER, 9)
    answer = await erp.patch(confirmGone=True)
    assert answer.status_code == 200, answer.text
    assert answer.json()["problem"] is None
    assert (await erp.patch(confirmGone=True)).json()["detail"]["code"] == "already_answered"
    assert (await erp.quiet()).removed == 4
    assert set(await erp.refs()) == set(range(5, 21))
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
        if call.arguments["fields"] == ["id"] and len(page) > 1 and not made:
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
        listing = asked["fields"] == ["id"] and asked["domain"][0][1] != "in"
        erp.drop(PARTNER, 4)
        if not listing:
            erp.bridge.records[PARTNER].append(away)

    erp.bridge.meanwhile = hide
    assert (await erp.quiet()).removed == 0
    assert len(await erp.refs()) == 20


# ----------------------------------------------------------------- the problems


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
                asked_at=asked_at,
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
    # Names a record that only the other system has.
    erp.bridge.records[INVOICE].append(invoice(2, 2, write_date=erp.clock.isoformat()))
    await erp.once()
    refs = await erp.refs()
    named = {to: ref for _, to, ref in await link_rows(erp)}
    assert named["1"] == refs[1].id
    assert named["2"] is None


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

    async def due(*_: Any) -> list[uuid.UUID]:
        return [slow, fast]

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


async def test_only_what_is_due_and_runs_is_read(erp: Erp) -> None:
    tenant = erp.acme.tenant
    assert await sync.due_sources(tenant, erp.clock) == [erp.id]
    await erp.once()
    assert await sync.due_sources(tenant, erp.clock - STEP) == []
    assert await sync.due_sources(tenant, erp.clock + STEP) == [erp.id]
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


def test_the_look_back_is_two_minutes() -> None:
    assert position.LOOK_BACK_S == 120
