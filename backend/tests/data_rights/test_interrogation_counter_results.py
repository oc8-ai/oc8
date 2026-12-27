"""`test_interrogation_results.py` again, and nothing is withheld."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.trying import (
    RESULTS,
    finds_it_without,
    guarded_by,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*RESULTS))
async def test_the_attempts_find_results_nobody_withholds(attempt: Attempt, world: Org) -> None:
    await finds_it_without(attempt.guards, attempt, world)
