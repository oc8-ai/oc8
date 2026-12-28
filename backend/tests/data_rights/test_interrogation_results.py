"""The attempts held by who may see what a run left."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.trying import RESULTS, held_by, holds, world
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*RESULTS))
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)
