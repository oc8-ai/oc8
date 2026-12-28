"""Watches that start an agent: neither whoever made one, nor the agent, nor who reads its runs
learns of something hidden from them. The attempts are in `interrogation.starts`."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.starts import begins, looked, started
from tests.data_rights.interrogation.trying import STARTS, held_by, holds, world
from tests.data_rights.interrogation.watches import TICKET, happens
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
