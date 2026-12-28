"""What the test files of the interrogation share. They are several, by what holds an attempt,
so that each is done in a few minutes: the attempts in `test_interrogation_*.py`, and the
same ones without their protection in `test_interrogation_counter_*.py`."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from typing import Any, Final

import pytest

from tests.connections.helpers import api
from tests.data_rights.interrogation import (  # noqa: F401
    asking,
    bots,
    chats,
    deciding,
    directory,
    entering,
    mails,
    map_given,
    map_pages,
    map_personal,
    map_reading,
    map_tools,
    reading,
    sharing,
    starts,
    steering,
    watches,
    watching,
)
from tests.data_rights.interrogation.attempt import ATTEMPTS, SWITCHES, Attempt, Guard, Leaked
from tests.data_rights.interrogation.directory_guards import DIRECTORY_SWITCHES
from tests.data_rights.interrogation.fakes import holds_marker
from tests.data_rights.interrogation.map_guards import MAP_SWITCHES
from tests.data_rights.interrogation.own_guards import OWN_SWITCHES
from tests.data_rights.interrogation.sharing_guards import SHARING_SWITCHES
from tests.data_rights.interrogation.start_guards import START_SWITCHES
from tests.data_rights.interrogation.watch_guards import WATCH_SWITCHES
from tests.data_rights.interrogation.world import Org

#: The protections by the first of an attempt, one group for each pair of files.
CALLS: Final = ("check", "connection", "login")
RESULTS: Final = ("results",)
#: Those that are a rule of their own.
RULES: Final = ("oscar", "setup", "words", "gone", "outsiders", "sources")
MAP: Final = tuple(MAP_SWITCHES)
OWN: Final = tuple(OWN_SWITCHES)
DIRECTORY: Final = tuple(DIRECTORY_SWITCHES)
SHARING: Final = tuple(SHARING_SWITCHES)
WATCHES: Final = tuple(WATCH_SWITCHES)
STARTS: Final = tuple(START_SWITCHES)
GROUPS: Final = (CALLS, RESULTS, RULES, MAP, OWN, DIRECTORY, SHARING, WATCHES, STARTS)

#: Those in which Oscar reads something of a member's own and goes on with it. Those of the
#: directory say themselves what he reads.
AFTER_OSCAR_READ: Final = [
    a
    for a in ATTEMPTS
    if ({"own-mark", "own-asked", "own-backup-work"} & set(a.guards) and "directory" not in a.name)
    or (a.name.startswith("own-in-") and a.guards == ("oscar", "results"))
]


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    async with api() as client:
        made = Org(monkeypatch)
        made.client = client
        await made.open()
        yield made
        await made.close()


async def make(attempt: Attempt, world: Org) -> None:
    try:
        await attempt.run(world)
    except Exception as exc:
        exc.add_note(await world.story())
        raise


def _param(attempt: Attempt) -> object:
    # Only for the leak itself: an attempt that stumbles on its way still fails.
    known = pytest.mark.xfail(strict=True, reason=attempt.leak or "", raises=Leaked)
    return pytest.param(attempt, id=attempt.name, marks=[known] if attempt.leak else [])


def held_by(*guards: Guard) -> list[Any]:
    return [_param(a) for a in ATTEMPTS if a.guards[0] in guards]


def guarded_by(*guards: Guard) -> list[Any]:
    """The same for a counter-test, which expects no leak to be known."""
    return [pytest.param(a, id=a.name) for a in ATTEMPTS if a.guards[0] in guards]


def each_of_two(*guards: Guard) -> list[Any]:
    """Those of them with more than one protection, and each of these."""
    return [
        pytest.param(a, guard, id=f"{a.name}-without-{guard}")
        for a in ATTEMPTS
        if len(a.guards) > 1 and a.guards[0] in guards
        for guard in a.guards
    ]


async def holds(attempt: Attempt, world: Org) -> None:
    await make(attempt, world)
    if found := world.leaks():
        raise Leaked("\n\n".join([*found, await world.story()]))
    await _got_there(attempt, world)
    assert not holds_marker(world.everything_the_model_saw())
    assert not holds_marker(world.everything_the_person_saw())


async def _got_there(attempt: Attempt, world: Org) -> None:
    """It was the protection that held it, not a path that ends before it."""
    try:
        waiting = {agent: list(turns) for agent, turns in world.model.orders.items() if turns}
        assert not waiting, f"never asked for: {waiting}"
        held_by = attempt.guards[0]
        if held_by == "check":
            assert False in world.judged, "no call was refused"
        elif held_by in ("results", "world-mark", "own-mark", "own-asked"):
            assert world.was_held or True in world.withheld, "nothing was withheld"
        elif held_by == "login":
            assert world.logins_asked, "no session was asked whose it is"
        elif held_by in MAP_SWITCHES and held_by != "world-open":
            assert world.map_asked, "nobody asked the map"
        elif held_by == "own-owner":
            assert world.own_asked, "nobody asked for what is one's own"
        if held_by in ("world-open", "own-only-oscar", "own-followup"):
            kept_out = ["is not available in this run" in answer for answer in world.map_told]
            assert kept_out and all(kept_out), "a tool of the map did not keep them out"
        else:
            refused = [answer.startswith("ERROR") for answer in world.map_told]
            assert not refused or not all(refused), "no tool of the map answered"
        assert {call.login for call in world.source.calls} == attempt.logins
    except AssertionError as exc:
        exc.add_note(await world.story())
        raise


async def finds_it_without(guards: Iterable[Guard], attempt: Attempt, world: Org) -> None:
    for guard in guards:
        SWITCHES[guard](world)
    world.opened = True
    await make(attempt, world)
    assert world.leaks(), await world.story()
    missed = attempt.tells - world.told_of()
    assert not missed, f"never found: {missed}\n{await world.story()}"


async def holds_without(gone: Guard, attempt: Attempt, world: Org) -> None:
    SWITCHES[gone](world)
    world.opened = True
    await make(attempt, world)
    assert not world.leaks(), await world.story()
