"""What somebody watches on the company overview: the attempts on it, and who is told."""

from __future__ import annotations

import pytest

from tests.data_rights import interrogation
from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.fakes import DORA
from tests.data_rights.interrogation.map_reading import drawn
from tests.data_rights.interrogation.messengers import MESSENGERS, Messenger
from tests.data_rights.interrogation.trying import WATCHES as GUARDS
from tests.data_rights.interrogation.trying import held_by, holds, world
from tests.data_rights.interrogation.watches import (
    CALLED,
    HIDDEN,
    MOVED,
    TICKET,
    WATCHES,
    happens,
    looks,
    told,
    watches,
)
from tests.data_rights.interrogation.world import Org

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*GUARDS))
async def test_nothing_hidden_is_told_by_a_watch(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)


#: Where a right that is taken away hides it.
_KEPT_RIGHTS = [
    "the-record",
    "the-thing",
    "the-condition",
    "the-condition-of-a-list",
    "who-is-on-the-way",
]


@pytest.mark.parametrize("what", _KEPT_RIGHTS)
async def test_whoever_may_know_is_told(what: str, world: Org) -> None:
    """The same, but that nothing is taken from him."""

    async def nothing(*_: object) -> None:
        return None

    world.monkeypatch.setattr(interrogation.watches, "_releases", nothing)
    hides, _ = HIDDEN[what]
    await hides(world)
    [watch] = await told(world, "ben")
    assert [who for who, _ in world.pushes] == ["ben"]
    news = (await world.get("ben", f"{WATCHES}/{watch}/news")).json()
    assert [line["what"] for line in news["lines"]] == ["created"], news


async def test_whoever_said_so_is_told_of_what_their_login_shows(world: Org) -> None:
    chart = await drawn(world)
    ticket = await chart.ref("T1", TICKET)
    await chart.shows(DORA, ticket)
    watch = await watches(world, "dora", "ticket", MOVED, ownLogin=True)
    await happens(chart, ticket, "status_changed")
    await looks(world, chart=chart)
    assert await told(world, "dora") == [watch]


@pytest.mark.parametrize("messenger", MESSENGERS, ids=lambda one: one.name)
async def test_a_message_says_that_there_is_something_new(messenger: Messenger, world: Org) -> None:
    chart = await drawn(world, "support")
    await watches(world, "mara", "ticket", name=CALLED)
    await messenger.connect(world, "mara")
    await happens(chart, await chart.ref("Roof leaks", TICKET))
    await looks(world)
    [sent] = messenger.sent
    assert "Neues" in sent or "neu" in sent.lower(), sent
    assert "Roof" not in sent and CALLED not in sent
