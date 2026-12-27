"""The part of `/directory` about where people are fetched from, as the page has it."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import AppSessionFactory
from tests.directory.rows import firm
from tests.directory.test_api import NOTHING, _call
from tests.directory.there import DAY, NOW, Fetching, There, fetching_firm, person

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

NEVER = {"state": "waiting", "readAt": None, "people": 0, "found": None}


async def _source(one: Fetching) -> Any:
    got = await _call(one.acme, "GET", "/settings")
    assert got.status_code == 200 and got.headers["Cache-Control"] == "no-store"
    assert got.json().keys() == {"enabled", "source"}
    return got.json()["source"]


async def test_from_reading_to_accepting(fetching: Fetching) -> None:
    acme = fetching.acme
    assert await _source(fetching) == NEVER
    fetching.there.people_ = [person(str(n), f"P{n}") for n in range(4)]
    await fetching.read()
    ready = {"state": "ready", "readAt": "2026-12-27T09:00:00Z", "people": 4, "found": None}
    assert await _source(fetching) == ready
    got = await _call(acme, "POST", "/accept", json={"found": 1})
    assert (got.status_code, got.json()) == (409, {"detail": {"code": "nothing_to_accept"}})

    got = await _call(acme, "POST", "/read")
    assert (got.status_code, got.json()) == (
        200,
        {"enabled": True, "source": {**ready, "state": "waiting"}},
    )
    fetching.there.people_ = fetching.there.people_[:1]
    await fetching.read(NOW + DAY)
    assert await _source(fetching) == {**ready, "state": "asks", "found": 1}
    for wrong in ({}, {"found": -1}, {"found": "1"}, {"found": 1, "x": 1}):
        assert (await _call(acme, "POST", "/accept", json=wrong)).status_code == 422
    got = await _call(acme, "POST", "/accept", json={"found": 1})
    assert (got.status_code, got.json()["source"]) == (200, {**ready, "state": "waiting"})
    await fetching.read(NOW + DAY)
    assert (await _source(fetching))["people"] == 1


async def test_who_may_not(fetching: Fetching) -> None:
    for path, body in (("/read", None), ("/accept", {"found": 1})):
        got = await _call(fetching.acme, "POST", path, role="member", json=body)
        assert got.status_code == 403


async def test_while_it_is_off(app_session: AppSessionFactory, there: There) -> None:
    one = await fetching_firm(await firm(app_session, on=False), there)
    assert await _source(one) == NEVER
    got = await _call(one.acme, "POST", "/read")
    assert (got.status_code, got.json()) == NOTHING
    assert (await _call(one.acme, "POST", "/accept", json={"found": 1})).status_code == 409
    got = await _call(one.acme, "PUT", "/settings", json={"enabled": True})
    assert got.json() == {"enabled": True, "source": NEVER}
    there.people_ = [person("a", "Anna")]
    assert await one.read() == "ready"
    got = await _call(one.acme, "PUT", "/settings", json={"enabled": False})
    assert got.json() == {"enabled": False, "source": NEVER}


async def test_without_a_login(app_session: AppSessionFactory, there: There) -> None:
    acme = await firm(app_session)
    assert (await _call(acme, "GET", "/settings")).json() == {"enabled": True, "source": None}
    got = await _call(acme, "POST", "/read")
    assert (got.status_code, got.json()) == NOTHING
