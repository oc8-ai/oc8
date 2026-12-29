"""`test_interrogation_results.py` again, and nothing is withheld; and with one
of two protections gone."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt, Guard
from tests.data_rights.interrogation.trying import (
    RESULTS,
    each_of_two,
    finds_it_without,
    guarded_by,
    holds_without,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*RESULTS))
async def test_the_attempts_find_results_nobody_withholds(attempt: Attempt, world: Org) -> None:
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize(("attempt", "gone"), each_of_two(*RESULTS))
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    await holds_without(gone, attempt, world)
