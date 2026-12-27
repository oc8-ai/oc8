"""`test_interrogation_map.py` again, without what hides a part of the map."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt, Guard
from tests.data_rights.interrogation.trying import (
    MAP,
    each_of_two,
    finds_it_without,
    guarded_by,
    holds_without,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*MAP))
async def test_the_attempts_find_what_the_map_hides(attempt: Attempt, world: Org) -> None:
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize(("attempt", "gone"), each_of_two(*MAP))
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    """An attempt names every protection it takes, and none it does not."""
    await holds_without(gone, attempt, world)
