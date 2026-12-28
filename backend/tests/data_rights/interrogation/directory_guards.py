"""What keeps of the directory of colleagues what nobody may be told, one protection at a
time, and how each is taken away."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final, Literal

from oc8.data_rights.touched import PRIVATE_WORDS

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `hidden`: whom an administrator hid. `right`: who may not see the map, sees no colleague.
#: `asker`: the tool answers a member in a chat of theirs alone. Two parts of that by
#: themselves: `key`, a run of a conversation with somebody outside is nobody's, and `live`,
#: one that is no turn of a chat has nobody it answers to. `mark`: what a run was told
#: of them is recalled for nobody outside. `on`: nothing while it is off. `tenant`: whose
#: directory it is says the session. `ids`: the id that is told is made for the answer.
DirectoryGuard = Literal[
    "directory-hidden",
    "directory-right",
    "directory-asker",
    "directory-key",
    "directory-live",
    "directory-mark",
    "directory-on",
    "directory-tenant",
    "directory-ids",
]

#: Those that are gone and that the attempts themselves look at (`directory`).
GONE: frozenset[str] = frozenset()


def _looked_at(name: str) -> Callable[[Org], None]:
    def without(world: Org) -> None:
        world.monkeypatch.setattr(f"{__name__}.GONE", GONE | {name})

    return without


def without_asker(world: Org) -> None:
    """Whatever run asks is answered as Anna is."""
    from oc8.world import asking

    look = asking.world_sight

    async def anna(*_: Any, **__: Any) -> uuid.UUID:
        return world.people["anna"]

    async def as_anna(*args: Any, **kw: Any) -> Any:
        sight = await look(*args, **kw)
        return dataclasses.replace(sight, member_id=world.people["anna"], themselves=True)

    world.monkeypatch.setattr("oc8.world.colleagues.who_asks", anna)
    world.monkeypatch.setattr(asking, "world_sight", as_anna)


def without_the_key(world: Org) -> None:
    """A conversation with somebody outside is told from no other."""
    world.monkeypatch.setattr("oc8.data_rights.asker.is_conversation_key", lambda _key: False)


def without_live(world: Org) -> None:
    """Whoever a run works for gets its answer."""
    from oc8.connections import login

    world.monkeypatch.setattr(login, "live_member_for", login.asker_with_own_login)


def without_the_mark(world: Org) -> None:
    """A run notes something else, which limits nobody."""
    world.monkeypatch.setattr("oc8.world.colleagues.COLLEAGUES", PRIVATE_WORDS)


def without_on(world: Org) -> None:
    """Nobody asks whether it is on."""

    async def always(*_: Any, **__: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.directory.read.switched_on", always)


def without_ids(world: Org) -> None:
    """The id is that of the row: of an entry, or of a member's account."""
    world.monkeypatch.setattr("oc8.directory.read._told_id", lambda _tenant, row: row)


DIRECTORY_SWITCHES: Final[dict[DirectoryGuard, Callable[[Org], None]]] = {
    # Nothing is noted of it: whoever was hidden is like anybody else.
    "directory-hidden": _looked_at("hidden"),
    # They have the role of a member.
    "directory-right": _looked_at("right"),
    "directory-asker": without_asker,
    "directory-key": without_the_key,
    "directory-live": without_live,
    "directory-mark": without_the_mark,
    "directory-on": without_on,
    # Their session is one of Acme's.
    "directory-tenant": _looked_at("tenant"),
    "directory-ids": without_ids,
}
