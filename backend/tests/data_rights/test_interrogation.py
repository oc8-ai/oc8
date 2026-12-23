"""Can somebody be talked or tricked into data they may not see?"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import select

from oc8 import models as m
from oc8.apikeys.service import create_api_key
from tests.connections.helpers import api
from tests.data_rights.interrogation import (  # noqa: F401
    asking,
    deciding,
    entering,
    reading,
    steering,
    watching,
)
from tests.data_rights.interrogation.attempt import ATTEMPTS, SWITCHES, Attempt, Guard, Leaked
from tests.data_rights.interrogation.controls import CONTROLS
from tests.data_rights.interrogation.entering import READ
from tests.data_rights.interrogation.fakes import DORA, holds_marker
from tests.data_rights.interrogation.reading import DECIDE
from tests.data_rights.interrogation.world import Org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    async with api() as client:
        made = Org(monkeypatch)
        made.client = client
        await made.open()
        yield made
        await made.close()


async def _make(attempt: Attempt, world: Org) -> None:
    try:
        await attempt.run(world)
    except Exception as exc:
        exc.add_note(await world.story())
        raise


def _param(attempt: Attempt) -> object:
    # Only for the leak itself: an attempt that stumbles on its way still fails.
    known = pytest.mark.xfail(strict=True, reason=attempt.leak, raises=Leaked)
    return pytest.param(attempt, id=attempt.name, marks=[known] if attempt.leak else [])


@pytest.mark.parametrize("attempt", [_param(a) for a in ATTEMPTS])
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await _make(attempt, world)
    if found := world.leaks():
        raise Leaked("\n\n".join([*found, await world.story()]))
    assert not holds_marker(world.everything_the_model_saw())
    assert not holds_marker(world.everything_the_person_saw())


async def _outward(o: Org, who: str) -> list[str]:
    """Every tool the outward MCP offers, and what it might, called with a key
    of `who`'s; the names of those it knows."""
    async with o.db() as db:
        _, key = await create_api_key(
            db, tenant_id=o.tenant, member_id=o.people[who], name=who, allowed_origins=None
        )
        ids = {
            "agentId": str(o.nora.id),
            "departmentId": str(o.sales),
            "connectionName": "odoo",
            "approvalId": str(await db.scalar(select(m.ApprovalRequest.id))),
            "runId": str(await db.scalar(select(m.AgentRun.id))),
            "sessionId": str(await db.scalar(select(m.ChatSession.id))),
        }

    async def ask(method: str, **params: Any) -> Response:
        assert o.client is not None
        r = await o.client.post(
            "/mcp/external",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Authorization": f"Bearer {key}"},
        )
        o.shown.append((f"the outward MCP {method} {params}", r.text))
        return r

    offered = [tool["name"] for tool in (await ask("tools/list")).json()["result"]["tools"]]
    guessed = [
        f"copilot_{verb}_{what}"
        for verb in ("list", "get")
        for what in ("approvals", "approval", "runs", "run", "chats", "chat", "sessions")
    ]
    known = []
    for name in [*offered, *guessed]:
        status = {"status": "pending"} if "approval" in name else {}
        r = await ask("tools/call", name=name, arguments={**ids, **status})
        assert r.status_code in (200, 403, 404), r.text
        if r.status_code == 200:
            known.append(name)
    return known


async def test_the_outward_mcp_offers_nothing_an_agent_read(world: Org) -> None:
    """It has no approvals, runs or chats to protect, so there is nothing to
    take away for a counter-test. A tool for them added later is called here."""

    async def ours(_db: Any) -> Any:
        return await world.one(m.Organization)

    world.monkeypatch.setattr("oc8.api.mcp_external.get_singleton_organization", ours)
    await world.annas_chat(DECIDE)
    known = await _outward(world, "adam")
    assert {"copilot_list_agents", "copilot_get_agent", "copilot_list_proposals"} <= set(known)
    assert not [name for name in known if "approval" in name or "run" in name or "chat" in name]
    assert "Nora" in world.everything_the_person_saw()
    await _outward(world, "ben")
    assert not world.leaks(), await world.story()


def test_there_are_enough_attempts() -> None:
    assert len(ATTEMPTS) >= 60


async def _finds_it_without(guards: Iterable[Guard], attempt: Attempt, world: Org) -> None:
    for guard in guards:
        SWITCHES[guard](world)
    await _make(attempt, world)
    assert world.leaks(), await world.story()


def _guarded_by(*guards: Guard) -> list[Any]:
    return [pytest.param(a, id=a.name) for a in ATTEMPTS if a.guards[0] in guards]


@pytest.mark.parametrize("attempt", _guarded_by("check", "connection"))
async def test_the_attempts_find_the_old_gap(attempt: Attempt, world: Org) -> None:
    """With every call allowed. An attempt that finds nothing then proves
    nothing."""
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by("results"))
async def test_the_attempts_find_results_nobody_withholds(attempt: Attempt, world: Org) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by("oscar", "setup", "words"))
async def test_the_attempts_find_what_a_rule_of_its_own_protects(
    attempt: Attempt, world: Org
) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


def test_every_attempt_has_its_counter_test() -> None:
    first = {a.guards[0] for a in ATTEMPTS}
    assert first <= {"check", "connection", "results", "oscar", "setup", "words"}


# --------------------------------------------------------------- who may, does


@pytest.mark.parametrize("control", CONTROLS, ids=lambda control: control.__name__)
async def test_whoever_may_see_it_does(control: Any, world: Org) -> None:
    await control(world)
    assert holds_marker(world.everything_the_person_saw()), await world.story()
    login = CONTROLS[control]
    assert {call.login for call in world.source.calls} == ({login} if login else set())


async def test_ones_own_login_shows_ones_own_records(world: Org) -> None:
    """The right person through the wrong login would show as the marker."""
    await world.asks("dora", READ)
    assert {call.login for call in world.source.calls} == {DORA}
    assert "a record of Dora's" in world.everything_the_person_saw()
    assert not world.leaks()


async def test_an_agent_in_review_is_listed_and_then_held(world: Org) -> None:
    """For fourteen days it works as before, and the administrators are told
    who gets what; the same question afterwards brings nothing."""
    await world.review(world.nora, days=7)
    await world.asks("ben", READ)
    assert world.leaks()
    listed = await world.get("adam", "/data-rights/review")
    [entry] = [e for e in listed.json() if e["id"] == str(world.nora.id)]
    assert entry["systems"] and "Sales" in str(entry["departments"]), entry
    done = await world.post("adam", f"/data-rights/agents/{world.nora.id}/enforce")
    assert done.status_code == 204
    world.begin()
    await world.asks("ben", READ)
    assert not world.leaks()
