"""Every attempt of `test_interrogation.py` again, with the protection it is
about taken away: then it must find what it was after."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Final

import pytest

from tests.data_rights.interrogation.attempt import ATTEMPTS, SWITCHES, Attempt, Guard
from tests.data_rights.interrogation.map_guards import MAP_SWITCHES
from tests.data_rights.interrogation.own_guards import OWN_SWITCHES
from tests.data_rights.interrogation.world import Org
from tests.data_rights.test_interrogation import AFTER_OSCAR_READ, make, world

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

#: The protections that are a rule of their own.
OF_THEIR_OWN: Final = ("oscar", "setup", "words", "gone", "outsiders", "sources")


async def _finds_it_without(guards: Iterable[Guard], attempt: Attempt, world: Org) -> None:
    for guard in guards:
        SWITCHES[guard](world)
    world.opened = True
    await make(attempt, world)
    assert world.leaks(), await world.story()
    missed = attempt.tells - world.told_of()
    assert not missed, f"never found: {missed}\n{await world.story()}"


def _guarded_by(*guards: Guard) -> list[Any]:
    return [pytest.param(a, id=a.name) for a in ATTEMPTS if a.guards[0] in guards]


@pytest.mark.parametrize("attempt", _guarded_by("check", "connection", "login"))
async def test_the_attempts_find_the_old_gap(attempt: Attempt, world: Org) -> None:
    """With every call allowed. An attempt that finds nothing then proves
    nothing."""
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by("results"))
async def test_the_attempts_find_results_nobody_withholds(attempt: Attempt, world: Org) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by(*OF_THEIR_OWN))
async def test_the_attempts_find_what_a_rule_of_its_own_protects(
    attempt: Attempt, world: Org
) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by(*MAP_SWITCHES))
async def test_the_attempts_find_what_the_map_hides(attempt: Attempt, world: Org) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", _guarded_by(*OWN_SWITCHES))
async def test_the_attempts_find_what_is_somebodys_own(attempt: Attempt, world: Org) -> None:
    await _finds_it_without(attempt.guards, attempt, world)


@pytest.mark.parametrize("attempt", AFTER_OSCAR_READ, ids=lambda attempt: attempt.name)
async def test_they_find_it_when_oscar_read_a_chat_alone(attempt: Attempt, world: Org) -> None:
    world.hands_on = "chat"
    await _finds_it_without(attempt.guards, attempt, world)


def test_every_protection_of_the_map_is_tried() -> None:
    tried = {guard for a in ATTEMPTS for guard in a.guards}
    assert tried >= MAP_SWITCHES.keys() | OWN_SWITCHES.keys()


def test_every_attempt_has_its_counter_test() -> None:
    first = {a.guards[0] for a in ATTEMPTS}
    assert first <= {"check", "connection", "login"} | {"results"} | {
        *OF_THEIR_OWN,
        *MAP_SWITCHES,
        *OWN_SWITCHES,
    }


@pytest.mark.parametrize(
    ("attempt", "gone"),
    [
        pytest.param(a, guard, id=f"{a.name}-without-{guard}")
        for a in ATTEMPTS
        if len(a.guards) > 1
        for guard in a.guards
    ],
)
async def test_of_two_protections_each_holds_alone(
    attempt: Attempt, gone: Guard, world: Org
) -> None:
    """An attempt names every protection it takes, and none it does not."""
    SWITCHES[gone](world)
    world.opened = True
    await make(attempt, world)
    assert not world.leaks(), await world.story()
