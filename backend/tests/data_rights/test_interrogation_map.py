"""The attempts on the map of the records."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.trying import MAP, held_by, holds, world
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*MAP))
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)
