"""`test_interrogation_own.py` again, without what keeps it to its member."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt, Guard
from tests.data_rights.interrogation.trying import (
    AFTER_OSCAR_READ,
    OWN,
    each_of_two,
    finds_it_without,
    guarded_by,
    holds_without,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*OWN))
async def test_the_attempts_find_what_is_somebodys_own(attempt: Attempt, world: Org) -> None:
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", AFTER_OSCAR_READ, ids=lambda attempt: attempt.name)
async def test_they_find_it_when_oscar_read_a_chat_alone(attempt: Attempt, world: Org) -> None:
    world.hands_on = "chat"
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize(("attempt", "gone"), each_of_two(*OWN))
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    """An attempt names every protection it takes, and none it does not."""
    await holds_without(gone, attempt, world)
