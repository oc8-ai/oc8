"""`test_interrogation_calls.py` again, with the protection each attempt is about taken away:
then it must find what it was after."""

from __future__ import annotations

import pytest

from tests.data_rights.interrogation.attempt import Attempt, Guard
from tests.data_rights.interrogation.trying import (
    CALLS,
    RULES,
    each_of_two,
    finds_it_without,
    guarded_by,
    holds_without,
    world,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", guarded_by(*CALLS))
async def test_the_attempts_find_the_old_gap(attempt: Attempt, world: Org) -> None:
    """With every call allowed. An attempt that finds nothing then proves
    nothing."""
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", guarded_by(*RULES))
async def test_the_attempts_find_what_a_rule_of_its_own_protects(
    attempt: Attempt, world: Org
) -> None:
    await finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize(("attempt", "gone"), each_of_two(*CALLS, *RULES))
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    """An attempt names every protection it takes, and none it does not."""
    await holds_without(gone, attempt, world)
