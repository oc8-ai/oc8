"""The attempts of `test_interrogation_starts.py` again, without what holds them."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt, Guard
from tests.data_rights.interrogation.trying import (
    STARTS,
    each_of_two,
    finds_it_without,
    guarded_by,
    holds_without,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*STARTS))
async def test_the_attempts_find_what_starting_an_agent_would_tell(
    attempt: Attempt, world: Org
) -> None:
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize(("attempt", "gone"), each_of_two(*STARTS))
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    await holds_without(gone, attempt, world)
