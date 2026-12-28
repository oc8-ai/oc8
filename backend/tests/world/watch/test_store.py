"""The member's own way to what they watch: they alone, and nothing of it tells of a record
that is hidden."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, select, text, update

from oc8 import models as m
from oc8.auth.principal import PrincipalKind
from oc8.auth.provider import get_identity_provider
from oc8.copilot.profile import offboard_member
from oc8.db.session import bind_member
from oc8.world.watch import store
from tests.connections.helpers import api
from tests.world.chart import Chart
from tests.world.test_page_api import ANNA
from tests.world.test_read import ADMIN, URL, _call
from tests.world.test_shared_notes import _loses_the_right
from tests.world.watch.fleet import fleet

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

BEN = "ben@acme.test"
MOVED = {"kind": "ticket", "what": "status_changed"}
NEW = {"kind": "ticket", "what": "created"}
NOTHING = (404, {"detail": {"code": "nothing_to_see"}})


async def _asked(chart: Chart, method: str, path: str = "", who: str = ANNA, **more: Any) -> Any:
    got = await _call(chart, method, f"/watches{path}", who, more.pop("role", "member"), **more)
    return got.status_code, got.json() if got.content else None


async def _make(chart: Chart, who: str = ANNA, **body: Any) -> Any:
    return await _asked(chart, "POST", who=who, json={"events": [NEW], **body})


async def _made(chart: Chart, who: str = ANNA, **body: Any) -> dict[str, Any]:
    status, made = await _make(chart, who, **body)
    assert status == 201, made
    watch: dict[str, Any] = made
    return watch


async def _mine(chart: Chart, who: str = ANNA) -> list[dict[str, Any]]:
    status, found = await _asked(chart, "GET", who=who)
    assert status == 200, found
    watches: list[dict[str, Any]] = found
    return watches


async def _rows(chart: Chart, member: uuid.UUID) -> list[m.WorldWatch]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, member)
        return list(await db.scalars(select(m.WorldWatch)))


async def _notice(chart: Chart, member: uuid.UUID, watch: str, **fields: Any) -> None:
    said = {"en": "Something is new", "de": "Es gibt Neues"}
    row = {"kind": "world.watch", "subject_id": uuid.UUID(watch), "title": said, "body": said}
    row |= {"tenant_id": chart.acme.tenant, "member_id": member, "link": "/overview"}
    await chart.add(m.MemberNotification(**{**row, **fields}))


async def _notices(chart: Chart) -> list[m.MemberNotification]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return list(await db.scalars(select(m.MemberNotification)))


# ---------------------------------------------------------------------------- making one


async def test_a_watch_on_a_thing(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts", "support", "sales")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        before = await db.scalar(select(func.clock_timestamp()))
    link = {"kind": "order", "open": True}
    events = [MOVED, NEW, MOVED]
    given = {"events": events, "link": link, "name": "The big one", "ownLogin": True}
    made = await _made(chart, refId=str(firm), **given)
    assert (made["on"]["kind"], made["on"]["listKind"]) == ("thing", None)
    assert (made["on"]["record"]["refId"], made["on"]["record"]["name"]) == (str(firm), "Solar21")
    assert made["events"] == [NEW, MOVED]
    told = ("openOnly", "link", "name", "ownLogin", "state", "newSince", "agent", "agentFinds")
    assert [made[one] for one in told] == [False, link, "The big one", True, "on", None, None, None]
    assert await _mine(chart) == [made]
    [row] = await _rows(chart, anna)
    assert before is not None and row.since > before
    async with chart.acme.app_session(chart.acme.tenant) as db:
        ref, source = await db.get_one(m.WorldRef, firm), chart.sources["odoo"]
        place = await db.get_one(m.WorldSource, source)
    record = (place.system_key, place.target, "res.partner", ref.record_id)
    assert (row.system_key, row.target, row.entity, row.record_id) == record


async def test_a_watch_on_a_list(chart: Chart) -> None:
    await chart.person("anna", "support")
    made = await _made(chart, listKind="ticket", openOnly=True)
    assert made["on"] == {"kind": "list", "record": None, "listKind": "ticket"}
    assert (made["openOnly"], made["state"], made["link"]) == (True, "on", None)
    second = await _made(chart, listKind="ticket")
    assert [one["id"] for one in await _mine(chart)] == [second["id"], made["id"]]


async def test_a_hidden_entry_is_answered_as_one_that_is_not_there(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna", "contacts", "support")
    for ref in (order, uuid.uuid4()):
        assert await _make(chart, refId=str(ref)) == NOTHING
    kinds = [
        await _make(chart, listKind=kind, events=[{"kind": kind, "what": "created"}])
        for kind in ("order", "never_heard_of")
    ]
    assert kinds == [(422, {"detail": {"code": "not_offered"}})] * 2
    assert await _rows(chart, anna) == []


async def test_only_what_is_offered_there(
    chart: Chart, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vans = await fleet(chart, tmp_path, monkeypatch)
    van, firm = [
        await vans.ref(name, entity, system="fleet")
        for name, entity in (("V1", "van"), ("Solar21", "firm"))
    ]
    team = await vans.acme.team("Vans")
    await vans.acme.release(team, "fleet", ("contacts", "projects"))
    anna = await vans.acme.person(ANNA, team)
    sold, came = [{"kind": "vehicle", "what": what} for what in ("closed", "created")]
    of_van, of_list = {"refId": str(van)}, {"listKind": "vehicle"}
    refused: list[dict[str, Any]] = [
        # It is there already.
        of_van | {"events": [came]},
        of_van | {"events": [sold, {"kind": "vehicle", "what": "paid"}]},
        # A kind that is hidden from her.
        of_van | {"events": [{"kind": "trip", "what": "done"}]},
        of_van | {"events": [sold], "link": {"kind": "trip", "open": False}},
        # A depot is never open, nor is a firm.
        of_van | {"events": [sold], "link": {"kind": "depot", "open": True}},
        {"listKind": "depot", "events": [{"kind": "depot", "what": "created"}], "openOnly": True},
    ]
    for body in refused:
        assert await _make(vans, **body) == (422, {"detail": {"code": "not_offered"}}), body
    assert await _rows(vans, anna) == []
    await _made(vans, **of_van, events=[sold], link={"kind": "depot", "open": False})
    await _made(vans, **of_list, events=[sold, came], openOnly=True)
    await _made(vans, refId=str(firm), events=[came], link={"kind": "vehicle", "open": True})


@pytest.mark.parametrize(
    "more", [{"name": ""}, {"name": "  "}, {"name": "a\0b"}, {"name": "x" * 201}, {"events": []}]
)
async def test_what_cannot_be_kept_is_refused(chart: Chart, more: dict[str, Any]) -> None:
    await chart.person("anna", "support")
    status, _ = await _make(chart, listKind="ticket", **more)
    assert status == 422


async def test_no_agent_is_started_yet(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    given = {"agentId": str(uuid.uuid4()), "task": "Look at it"}
    refused = (422, {"detail": {"code": "agents_not_yet"}})
    assert await _make(chart, listKind="ticket", **given) == refused
    assert await _rows(chart, anna) == []


async def test_at_most_so_many(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also at the same moment. One that ended takes no place, nor does somebody else's."""
    monkeypatch.setattr(store, "MOST_WATCHES", 2)
    anna = await chart.person("anna", "support")
    await chart.person("ben", "support")
    await _made(chart, BEN, listKind="ticket")
    answers = await asyncio.gather(*(_make(chart, listKind="ticket") for _ in range(4)))
    assert sorted(status for status, _ in answers) == [201, 201, 409, 409]
    too_many = (409, {"detail": {"code": "too_many_watches"}})
    assert await _make(chart, listKind="ticket") == too_many
    first, second = await _rows(chart, anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, anna)
        ended = update(m.WorldWatch).where(m.WorldWatch.id == first.id)
        await db.execute(ended.values(ended_at=func.now()))
    await _made(chart, listKind="ticket")
    assert await _asked(chart, "DELETE", f"/{second.id}") == (204, None)
    await _made(chart, listKind="ticket")
    assert sorted(one["state"] for one in await _mine(chart)) == ["ended", "on", "on"]


# ------------------------------------------------------------------------- nobody else's


async def test_nobody_else_sees_changes_or_ends_it(
    chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts", "support")
    await chart.person("ben", "contacts", "support")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        audited = await db.scalar(select(func.count()).select_from(m.AuditEvent))
    with caplog.at_level(logging.DEBUG, logger="oc8"):
        made = await _made(chart, refId=str(firm), name="MARK77", ownLogin=True)
        for who, role in ((BEN, "member"), (ADMIN, "org_admin")):
            assert await _asked(chart, "GET", who=who, role=role) == (200, [])
            for one in (made["id"], str(uuid.uuid4())):
                for method, more in (("PATCH", {"json": {"ownLogin": False}}), ("DELETE", {})):
                    asked = await _asked(chart, method, f"/{one}", who, role=role, **more)
                    assert asked == NOTHING
        assert await _mine(chart) == [made]
        assert await _asked(chart, "DELETE", f"/{made['id']}") == (204, None)
    assert await _rows(chart, anna) == []
    # Personal: neither a log nor the audit says that somebody watches.
    assert "MARK77" not in caplog.text and made["id"] not in caplog.text
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.AuditEvent)) == audited


async def test_a_token_that_is_not_a_persons_has_none(chart: Chart) -> None:
    await chart.person("anna", "support")
    made = await _made(chart, listKind="ticket")
    for kind, status in (("agent", 403), ("plugin", 404)):
        token = get_identity_provider().mint(
            tenant_id=chart.acme.tenant,
            subject=ANNA,
            role="org_admin",
            kind=cast(PrincipalKind, kind),
            scopes=["world:view"],
        )
        auth = {"Authorization": f"Bearer {token}"}
        async with api() as client:
            listed = await client.get(f"{URL}/watches", headers=auth)
            ended = await client.delete(f"{URL}/watches/{made['id']}", headers=auth)
        assert made["id"] not in listed.text
        assert ended.status_code == status
    assert len(await _mine(chart)) == 1


async def test_who_was_removed_reaches_none(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    made = await _made(chart, listKind="ticket")
    await chart.acme.change(m.OrgMember, anna, deleted_at=dt.datetime.now(dt.UTC))
    # Their session may still be valid.
    assert await _mine(chart) == []
    assert await _asked(chart, "DELETE", f"/{made['id']}") == NOTHING
    assert await _make(chart, listKind="ticket") == NOTHING


# ------------------------------------------------------------------- when a right is lost


async def test_hidden_and_gone_look_the_same(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    hidden = await chart.ref("Solar Nord", "sale.order")
    anna = await chart.person("anna", "contacts", "support", "sales")
    await _made(chart, refId=str(firm))
    done = {"kind": "order", "what": "confirmed"}
    await _made(chart, refId=str(hidden), events=[done])
    await _made(chart, listKind="order", events=[done])
    assert [one["state"] for one in await _mine(chart)] == ["on"] * 3
    team = await chart.acme.team("Without sales")
    await chart.acme.release(team, "odoo", ("contacts", "support"))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(
            update(m.OrgMemberDepartment)
            .where(m.OrgMemberDepartment.member_id == anna)
            .values(department_id=team)
        )
    list_, order, company = await _mine(chart)
    assert (list_["state"], company["state"]) == ("nothing_found", "on")
    assert (order["state"], order["on"]["record"]) == ("nothing_found", None)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.delete(await db.get_one(m.WorldRef, hidden))
    assert (await _mine(chart))[1] == order


async def test_a_silent_system_is_not_nothing(chart: Chart) -> None:
    """Whether it is there only the member's own login shows, and its system is away."""
    firm, other = await chart.ref("Solar21"), await chart.ref("Solar Nord")
    anna = await chart.person("anna", "support")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, other)
    made = await _made(chart, refId=str(firm))
    await _made(chart, refId=str(other))
    await chart.opens(other)
    await chart.forget()
    [seen, lost] = await _mine(chart)
    assert (seen["state"], lost["state"], lost["on"]["record"]) == ("on", "nothing_found", None)
    await chart.forget()
    chart.bridge.fails = RuntimeError("away")
    for one in await _mine(chart):
        assert (one["state"], one["on"]["record"]) == ("on", None)
    # To take the login back or to end it, no system is needed.
    path = f"/{made['id']}"
    assert await _asked(chart, "PATCH", path, json={"ownLogin": False}) == (204, None)
    assert await _asked(chart, "DELETE", path) == (204, None)


@pytest.mark.parametrize("state", ["filling", "paused", "failed"])
async def test_while_a_system_is_read_anew_nothing_is_known_to_be_gone(
    chart: Chart, state: str
) -> None:
    """As after another login: all is removed and comes back little by little."""
    await chart.on("desk")
    firm, other = await chart.ref("Solar21"), await chart.ref("Solar Nord", system="desk")
    await chart.person("anna", "contacts", desk=True)
    for ref in (firm, other):
        await _made(chart, refId=str(ref))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldRef))
        source = await db.get_one(m.WorldSource, chart.sources["odoo"])
        source.state = state
    # The other system has all it had.
    assert [one["state"] for one in await _mine(chart)] == ["nothing_found", "on"]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        (await db.get_one(m.WorldSource, chart.sources["odoo"])).state = "live"
    assert [one["state"] for one in await _mine(chart)] == ["nothing_found"] * 2


async def test_without_the_right_to_the_map_one_ends_them(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts", "support")
    made = await _made(chart, refId=str(firm), ownLogin=True)
    await _made(chart, listKind="ticket")
    await _loses_the_right(chart, anna)
    status, _ = await _make(chart, listKind="ticket")
    assert status == 403
    for one in await _mine(chart):
        assert (one["state"], one["on"]["record"]) == ("nothing_found", None)
    path = f"/{made['id']}"
    assert await _asked(chart, "PATCH", path, json={"ownLogin": False}) == (204, None)
    assert [one["ownLogin"] for one in await _mine(chart)] == [False, False]
    assert await _asked(chart, "DELETE", path) == (204, None)
    assert len(await _mine(chart)) == 1


@pytest.mark.parametrize("sent", [{"ownLogin": True}, {}, {"ownLogin": False, "name": "x"}])
async def test_the_own_login_is_only_taken_back(chart: Chart, sent: dict[str, Any]) -> None:
    await chart.person("anna", "support")
    made = await _made(chart, listKind="ticket", ownLogin=True)
    status, _ = await _asked(chart, "PATCH", f"/{made['id']}", json=sent)
    assert status == 422
    assert [one["ownLogin"] for one in await _mine(chart)] == [True]


# --------------------------------------------------------------------------- what goes


async def test_the_unread_notice_goes_with_the_watch(chart: Chart) -> None:
    anna, ben = [await chart.person(name, "support") for name in ("anna", "ben")]
    first, second = [await _made(chart, listKind="ticket") for _ in range(2)]
    at = dt.datetime(2026, 12, 1, tzinfo=dt.UTC)
    await _notice(chart, anna, first["id"], read_at=at)
    await _notice(chart, anna, first["id"], created_at=at)
    await _notice(chart, anna, second["id"], created_at=at)
    # Of something else that has the same id.
    await _notice(chart, anna, first["id"], kind="run.failed")
    await _notice(chart, ben, first["id"])
    assert [one["newSince"] for one in await _mine(chart)] == ["2026-12-01T00:00:00Z"] * 2
    assert await _asked(chart, "DELETE", f"/{first['id']}") == (204, None)
    left = {
        (one.member_id, str(one.subject_id), one.kind, one.read_at is None)
        for one in await _notices(chart)
    }
    assert left == {
        (anna, first["id"], "world.watch", False),
        (anna, second["id"], "world.watch", True),
        (anna, first["id"], "run.failed", True),
        (ben, first["id"], "world.watch", True),
    }


async def test_a_notice_that_was_read_is_not_new(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    made = await _made(chart, listKind="ticket")
    await _notice(chart, anna, made["id"], read_at=dt.datetime.now(dt.UTC))
    assert (await _mine(chart))[0]["newSince"] is None


async def test_who_leaves_watches_nothing_more(chart: Chart) -> None:
    ticket = await chart.ref("T1", "helpdesk.ticket")
    await chart.event(ticket, "created")
    anna, ben = [await chart.person(name, "support") for name in ("anna", "ben")]
    for member, who in ((anna, ANNA), (ben, BEN)):
        made = await _made(chart, who, listKind="ticket")
        await _notice(chart, member, made["id"])
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, member)
            event = await db.scalar(select(m.WorldEvent.id))
            hit = {"tenant_id": chart.acme.tenant, "member_id": member, "event_id": event}
            db.add(m.WorldWatchHit(watch_id=uuid.UUID(made["id"]), **hit))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await offboard_member(db, tenant_id=chart.acme.tenant, member_id=anna)
    assert (await _rows(chart, anna), len(await _rows(chart, ben))) == ([], 1)
    for member, left in ((anna, 0), (ben, 1)):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, member)
            assert await db.scalar(text("SELECT count(*) FROM world_watch_hit")) == left
    assert [one.member_id for one in await _notices(chart)] == [ben]
