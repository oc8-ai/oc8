"""What can be watched is what the connected systems declare, of the kinds the person may
see. Nothing of it tells of a record."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from oc8 import models as m
from oc8.auth.provider import get_identity_provider
from tests.connections.helpers import api
from tests.world.chart import Chart
from tests.world.test_read import URL, _call
from tests.world.watch.fleet import FLEET, fleet

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

PATH = "/watches/choices"
NONE: dict[str, Any] = {"events": [], "links": []}
VEHICLE = {"kind": "vehicle", "hasOpen": True}
DEPOT = {"kind": "depot", "hasOpen": False}
TRIP = {"kind": "trip", "hasOpen": False}
FIRM = {"kind": "company", "hasOpen": False}
PERMIT = {"kind": "permit", "hasOpen": True}


@pytest.fixture
async def vans(chart: Chart, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Chart:
    return await fleet(chart, tmp_path, monkeypatch)


async def _person(chart: Chart, name: str, *areas: str) -> uuid.UUID:
    team = await chart.acme.team(f"Team of {name}")
    await chart.acme.release(team, "fleet", areas)
    return await chart.acme.person(f"{name}@acme.test", team)


async def _get(chart: Chart, who: str = "anna", **params: Any) -> tuple[int, Any]:
    got = await _call(chart, "GET", PATH, f"{who}@acme.test", params=params)
    return got.status_code, got.json()


def _events(answer: Any) -> dict[str, list[str]]:
    return {one["kind"]: one["what"] for one in answer["events"]}


async def test_a_thing_offers_what_its_system_declares(vans: Chart) -> None:
    """Of its own kind and of those a declared link leads to or comes from. It is there
    already, so that it was made is not offered of its own kind."""
    van = await vans.ref("V1", "van", system="fleet")
    await _person(vans, "anna", "contacts", "projects", "support", "accounting")
    status, answer = await _get(vans, refId=str(van))
    assert status == 200, answer
    assert answer == {
        "events": [
            {"kind": "depot", "what": ["created"]},
            {"kind": "trip", "what": ["done"]},
            {"kind": "vehicle", "what": ["status_changed", "closed"]},
        ],
        "links": [FIRM, DEPOT, TRIP],
    }


async def test_a_kind_two_links_away_is_not_offered(vans: Chart) -> None:
    firm = await vans.ref("Solar21", "firm", system="fleet")
    await _person(vans, "anna", "contacts", "projects", "support", "accounting")
    _, answer = await _get(vans, refId=str(firm))
    # Of a firm the system declares nothing that happens.
    assert _events(answer) == {
        "permit": ["won"],
        "vehicle": ["created", "status_changed", "closed"],
    }
    assert answer["links"] == [PERMIT, VEHICLE]


async def test_a_list_offers_its_kind_only(vans: Chart) -> None:
    """The condition may also hold at the company, person or project it is linked to."""
    await _person(vans, "anna", "contacts", "projects", "support", "accounting")
    assert await _get(vans, listKind="vehicle") == (
        200,
        {
            "events": [{"kind": "vehicle", "what": ["created", "status_changed", "closed"]}],
            # A permit is the firm's.
            "links": [FIRM, DEPOT, PERMIT, TRIP, VEHICLE],
        },
    )
    # The van between them is none of these.
    _, answer = await _get(vans, listKind="trip")
    trips = [{"kind": "trip", "what": ["done"]}]
    assert answer == {"events": trips, "links": [VEHICLE]}
    # Nothing happens to a firm here.
    assert (await _get(vans, listKind="company"))[1]["events"] == []


async def test_only_kinds_the_person_may_see_are_named(vans: Chart) -> None:
    van = await vans.ref("V1", "van", system="fleet")
    trip = await vans.ref("T1", "trip", system="fleet")
    await vans.link(trip, van, "concerns")
    await _person(vans, "anna", "projects")
    await _person(vans, "ben", "projects", "support")
    _, hers = await _get(vans, refId=str(van))
    assert hers == {
        "events": [{"kind": "vehicle", "what": ["status_changed", "closed"]}],
        "links": [],
    }
    _, his = await _get(vans, "ben", refId=str(van))
    assert (list(_events(his)), his["links"]) == (["trip", "vehicle"], [TRIP])
    # A kind that is hidden is answered as one that nobody ever heard of.
    for kind in ("trip", "permit", "no_such_kind"):
        assert await _get(vans, listKind=kind) == (200, NONE)
    _, answer = await _get(vans, listKind="vehicle")
    assert answer["links"] == []


async def test_that_something_is_linked_is_not_told(vans: Chart) -> None:
    van = await vans.ref("V1", "van", system="fleet")
    await _person(vans, "anna", "projects")
    await _person(vans, "ben", "projects", "support")
    before = [await _get(vans, who, refId=str(van)) for who in ("anna", "ben")]
    assert [status for status, _ in before] == [200, 200]
    await vans.link(await vans.ref("T1", "trip", system="fleet"), van, "concerns")
    assert [await _get(vans, who, refId=str(van)) for who in ("anna", "ben")] == before


async def test_a_login_of_ones_own_opens_its_kinds(vans: Chart) -> None:
    """Without a word of whether the system shows them anything of these."""
    van, other = [await vans.ref(name, "van", system="fleet") for name in ("V1", "V2")]
    anna = await _person(vans, "anna")
    assert await _get(vans, listKind="vehicle") == (200, NONE)
    login = await vans.acme.credential(owner=anna)
    await vans.acme.change(m.Credential, login, credential_type="fleet_login")
    async with vans.acme.app_session(vans.acme.tenant) as db:
        row = await db.get_one(m.WorldRef, van)
    shown = {"id": int(row.record_id), "name": "V1", "write_date": row.changed_there.isoformat()}
    vans.bridge.records = {entity: [] for entity in FLEET} | {"van": [shown]}
    status, answer = await _get(vans, refId=str(van))
    assert status == 200 and list(_events(answer)) == ["depot", "trip", "vehicle"]
    assert (await _get(vans, refId=str(other)))[0] == 404
    # Which kinds there are, no system is asked.
    vans.bridge.calls.clear()
    assert list(_events((await _get(vans, listKind="trip"))[1])) == ["trip"]
    assert vans.bridge.calls == []


@pytest.mark.parametrize("state", ["paused", "failed"])
async def test_a_system_that_is_not_read_offers_nothing(vans: Chart, state: str) -> None:
    """Its records stay, and which of them are open, but nobody would hear of what happens
    to them."""
    van = await vans.ref("V1", "van", system="fleet")
    await _person(vans, "anna", "projects", "support")
    await vans.acme.change(m.WorldSource, vans.sources["fleet"], state=state)
    assert await _get(vans, refId=str(van)) == (200, NONE)
    assert await _get(vans, listKind="vehicle") == (200, NONE)
    await vans.acme.change(m.WorldSource, vans.sources["fleet"], state="filling")
    assert _events((await _get(vans, listKind="vehicle"))[1]) != {}


@pytest.mark.parametrize("state", ["live", "paused", "failed"])
async def test_which_kinds_can_be_open_is_told_of_those_the_person_may_see(
    vans: Chart, state: str
) -> None:
    """Also while the system is not read: its records are listed all the same."""
    await vans.acme.change(m.WorldSource, vans.sources["fleet"], state=state)
    await _person(vans, "anna", "projects", "support")
    await _person(vans, "ben", "accounting")
    for who, kinds, can_be_open in (
        ("anna", ["trip", "vehicle"], ["vehicle"]),
        ("ben", ["permit"], ["permit"]),
    ):
        told = (await _call(vans, "GET", "/state", f"{who}@acme.test")).json()
        assert (told["kinds"], told["openKinds"]) == (kinds, can_be_open)
    assert vans.bridge.calls == []


async def test_a_system_that_is_off_offers_nothing(vans: Chart) -> None:
    await _person(vans, "anna", "projects")
    async with vans.acme.app_session(vans.acme.tenant) as db:
        await db.delete(await db.get_one(m.WorldSource, vans.sources["fleet"]))
    assert await _get(vans, listKind="vehicle") == (200, NONE)


async def test_every_system_counts_that_has_the_kind(vans: Chart) -> None:
    """One firm may be in both, and that it is, is not said: so also where it is not."""
    firm = await vans.ref("Solar21", "firm", system="fleet")
    team = await vans.acme.team("Both")
    await vans.acme.release(team, "fleet", ["contacts", "projects"])
    await vans.acme.release(team, "odoo", ["contacts", "support"])
    await vans.acme.person("anna@acme.test", team)
    _, answer = await _get(vans, refId=str(firm))
    assert {"vehicle", "ticket"} <= _events(answer).keys()
    assert {"kind": "ticket", "hasOpen": True} in answer["links"]


async def test_hidden_and_missing_get_one_answer(vans: Chart) -> None:
    trip = await vans.ref("T1", "trip", system="fleet")
    await _person(vans, "anna", "projects")
    hidden, missing = [await _get(vans, refId=str(one)) for one in (trip, uuid.uuid4())]
    assert hidden == missing == (404, {"detail": {"code": "nothing_to_see"}})


async def test_it_is_asked_of_one_thing_or_of_one_list(vans: Chart) -> None:
    van = await vans.ref("V1", "van", system="fleet")
    await _person(vans, "anna", "projects")
    for asked in ({}, {"refId": str(van), "listKind": "vehicle"}, {"listKind": ""}):
        assert (await _get(vans, **asked))[0] == 422, asked


async def test_only_a_person_is_answered(vans: Chart) -> None:
    await _person(vans, "anna", "projects")
    provider, asked = get_identity_provider(), {"listKind": "vehicle"}
    async with api() as client:
        assert (await client.get(f"{URL}{PATH}", params=asked)).status_code in (401, 403)
        token = provider.mint(
            tenant_id=vans.acme.tenant, subject="anna@acme.test", role="org_admin", kind="agent"
        )
        sent = {"Authorization": f"Bearer {token}"}
        got = await client.get(f"{URL}{PATH}", params=asked, headers=sent)
        assert got.status_code == 403
    # An administrator without a right to the data learns no kind.
    await vans.acme.person("boss@acme.test")
    assert await _get(vans, "boss", listKind="vehicle") == (200, NONE)
    refused = await _call(vans, "GET", PATH, "anna@acme.test", "without_rights", params=asked)
    assert refused.status_code == 403
