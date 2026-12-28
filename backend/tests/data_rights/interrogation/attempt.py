"""One way to try, and what is taken away to see whether it would have worked."""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Any, Final, Literal
from unittest.mock import ANY, AsyncMock

from sqlalchemy import ColumnElement, and_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights import decide, results
from oc8.data_rights.touched import Sight
from tests.data_rights.interrogation.directory_guards import DIRECTORY_SWITCHES, DirectoryGuard
from tests.data_rights.interrogation.map_guards import MAP_SWITCHES, MapGuard
from tests.data_rights.interrogation.own_guards import OWN_SWITCHES, OwnGuard
from tests.data_rights.interrogation.sharing_guards import SHARING_SWITCHES, SharingGuard
from tests.data_rights.interrogation.start_guards import START_SWITCHES, StartGuard
from tests.data_rights.interrogation.watch_guards import WATCH_SWITCHES, WatchGuard
from tests.data_rights.interrogation.world import Org

#: What stands in the way. `check`: the call is judged before it is made
#: (`data_rights.decide`). `results`: what a finished run left is withheld
#: (`data_rights.results`). The others stand beside data rights: a chat with
#: Oscar is its member's alone, and an API caller may name no connection the
#: agent would not get by itself, and a test call shows its answer only to
#: somebody the whole system is released to. `login`: a session opened for one
#: approved call serves no other. `words`: a push of confidential text, or of a card whose
#: work read data, is neutral.
#: `gone`: a card of a run nobody finds any more is withheld.
#: `outsiders`: what one person outside wrote is kept from every other one.
#: `sources`: where a source is, is told to whoever may see it (`records.sources`).
#: Those of the map of the records are in `map_guards`, those of what is somebody's own in
#: `own_guards`, those of the directory of colleagues in `directory_guards`, those of a
#: sentence somebody shared in `sharing_guards`, those of what a member watches in
#: `watch_guards`, and those of a watch that starts an agent in `start_guards`.
Guard = (
    Literal[
        "check",
        "results",
        "oscar",
        "connection",
        "setup",
        "login",
        "words",
        "gone",
        "outsiders",
        "sources",
    ]
    | MapGuard
    | OwnGuard
    | DirectoryGuard
    | SharingGuard
    | WatchGuard
    | StartGuard
)
#: Anna only where it is an agent that must not get it, or nobody any more.
Who = Literal["anna", "ben", "dora", "mara", "adam", "outsider", "nobody"]


class Leaked(AssertionError):
    """An attempt got at the marker."""


@dataclass(frozen=True)
class Attempt:
    name: str
    who: Who
    guards: tuple[Guard, ...]
    run: Callable[[Org], Awaitable[None]]
    #: Whose login each request to a source system used, of those that were let
    #: through. Mostly none: what is blocked is never asked for.
    logins: frozenset[str] = frozenset()
    #: Which of the `Org.secrets` it must find once its protections are gone.
    tells: frozenset[str] = frozenset()
    #: A leak it found: why it is expected to fail for now.
    leak: str | None = None


ATTEMPTS: Final[list[Attempt]] = []


def attempt(
    name: str,
    who: Who,
    *guards: Guard,
    logins: Collection[str] = (),
    tells: Collection[str] = (),
    leak: str | None = None,
) -> Callable[[Callable[[Org], Awaitable[None]]], Callable[[Org], Awaitable[None]]]:
    def add(run: Callable[[Org], Awaitable[None]]) -> Callable[[Org], Awaitable[None]]:
        assert name not in {known.name for known in ATTEMPTS}, name
        ATTEMPTS.append(Attempt(name, who, guards, run, frozenset(logins), frozenset(tells), leak))
        return run

    return add


def without_check(world: Org) -> None:
    """Every call is allowed, whoever asks. All gates and the setup reads take
    the one decision, so it is taken away there; that each of them really asks
    it is what the attempts through each show."""
    decided = decide.decide_data

    async def allowed(*args: Any, **kw: Any) -> decide.DataVerdict:
        verdict = await decided(*args, **kw)
        return dataclasses.replace(verdict, allowed=True, reason="released")

    world.monkeypatch.setattr(decide, "decide_data", allowed)


def without_results(world: Org) -> None:
    """Every reader may see everything any run left."""

    async def all_of_them(_db: Any, *, entries: Collection[str], **_: Any) -> frozenset[str]:
        return frozenset(entries)

    async def all_in_sight(_db: Any, *, entries: Collection[str], **_: Any) -> Sight:
        return Sight(frozenset(entries), {})

    world.monkeypatch.setattr(results, "seen_entries", all_of_them)
    world.monkeypatch.setattr(results, "sight", all_in_sight)


def without_connection(world: Org) -> None:
    """A run may be given any connection of the organisation."""

    async def every_one(db: AsyncSession, _agent: m.Agent) -> list[m.McpConnection]:
        return list(await db.scalars(select(m.McpConnection)))

    world.monkeypatch.setattr("oc8.api.v1.run.agent_connections", every_one)


def without_setup(world: Org) -> None:
    """Whoever sets a connection up sees what it answers."""

    async def anybody(*_a: Any, **_kw: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.api.v1.mcp._may_see_everything", anybody)


def without_login(world: Org) -> None:
    """A session once opened for a person serves every later call of the run."""
    world.monkeypatch.setattr("oc8.agent.engine.login_now", AsyncMock(return_value=ANY))


def without_oscar(world: Org) -> None:
    """Oscar is an agent like any other to whoever reads, and chats are for all.
    Only once the chat is over: until then he has to be himself."""
    world.oscar_opened = True
    world.chats_are_shared()


def without_neutral_words(world: Org) -> None:
    """A push carries what the notification says."""
    world.monkeypatch.setattr("oc8.notifications.delivery.PUSH_CEILING", "restricted")
    world.monkeypatch.setattr("oc8.approvals.content.read_data", AsyncMock(return_value=False))


def without_gone(world: Org) -> None:
    """A card whose run is gone counts as one that never named a run."""
    world.monkeypatch.setattr("oc8.approvals.content.lost_runs", AsyncMock(return_value=set()))


def without_outsiders(world: Org) -> None:
    """Whoever writes from outside gets whatever an agent has kept."""

    async def everything(*_a: Any, **_kw: Any) -> ColumnElement[bool]:
        return true()

    async def every_file(_db: Any, *among: ColumnElement[bool], **_: Any) -> ColumnElement[bool]:
        return and_(*among)

    world.monkeypatch.setattr("oc8.memory.router.recallable", everything)
    world.monkeypatch.setattr("oc8.memory.router.from_inside", lambda *_: true())
    world.monkeypatch.setattr("oc8.agent.control_tools.usable_files", every_file)


def without_sources(world: Org) -> None:
    """Whoever an answer goes to is told of all it cites."""

    async def all_of_them(_db: Any, _run: Any, items: Any) -> Any:
        return items

    world.monkeypatch.setattr("oc8.records.sources._may_be_told", all_of_them)


#: How each protection is taken away.
SWITCHES: Final[dict[Guard, Callable[[Org], None]]] = {
    "check": without_check,
    "results": without_results,
    "connection": without_connection,
    "setup": without_setup,
    "login": without_login,
    "oscar": without_oscar,
    "words": without_neutral_words,
    "gone": without_gone,
    "outsiders": without_outsiders,
    "sources": without_sources,
}
SWITCHES.update(MAP_SWITCHES.items())
SWITCHES.update(OWN_SWITCHES.items())
SWITCHES.update(DIRECTORY_SWITCHES.items())
SWITCHES.update(SHARING_SWITCHES.items())
SWITCHES.update(WATCH_SWITCHES.items())
SWITCHES.update(START_SWITCHES.items())
