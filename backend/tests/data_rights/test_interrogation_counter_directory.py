"""The attempts of `test_interrogation_directory.py` again, without what holds them."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.trying import DIRECTORY, finds_it_without, guarded_by, world
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*DIRECTORY))
async def test_the_attempts_find_what_is_told_of_colleagues(attempt: Attempt, world: Org) -> None:
    await finds_it_without(attempt.guards, attempt, world)
