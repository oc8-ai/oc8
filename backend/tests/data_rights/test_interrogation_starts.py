"""Watches that start an agent: neither whoever made one, nor the agent, nor who reads its runs
learns of something hidden from them. The attempts are in `interrogation.starts`."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.starts import _bobs, _look_at, begins, looked, started
from tests.data_rights.interrogation.trying import STARTS, held_by, holds, world
from tests.data_rights.interrogation.watches import OPEN_ORDER, ORDER, TICKET, happens
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*STARTS))
async def test_nothing_hidden_is_told_by_a_start(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)


async def test_what_both_see_starts_it(world: Org) -> None:
    """Else all of the above would be held by nothing at all."""
    chart, _ = await begins(world, world.finn, "contacts", "support")
    await happens(chart, await chart.ref("T1", TICKET))
    await looked(world)
    assert [run.agent_id for run in await started(world)] == [world.finn.id]


async def test_a_condition_both_see_starts_it(world: Org) -> None:
    await world.w.release(world.finance, "odoo", ("sales",))
    chart, _ = await begins(world, world.finn, "contacts", "support", "sales", **OPEN_ORDER)
    ticket = await chart.ref("T1", TICKET)
    await chart.link(ticket, await chart.ref("S1", ORDER, is_open=True), "concerns")
    await happens(chart, ticket)
    await looked(world)
    assert [run.agent_id for run in await started(world)] == [world.finn.id]


async def test_what_was_read_for_it_and_both_see_starts_it(world: Org) -> None:
    chart, _ = await begins(world, world.finn, "contacts", "support", "accounting")
    await happens(chart, await chart.ref("T1", TICKET), read=[chart.entry("accounting")])
    await looked(world)
    assert [run.agent_id for run in await started(world)] == [world.finn.id]


async def test_what_its_owner_sees_starts_their_own_agent(world: Org) -> None:
    _, bob, ticket = await _bobs(world)
    world.model.will(bob.id, _look_at(ticket))
    await looked(world)
    assert [run.agent_id for run in await started(world)] == [bob.id]
    assert [answer.startswith("ERROR") for answer in world.map_told] == [False]
