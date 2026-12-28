"""A watch somebody wants, before there is one: whether it is offered to them. The page and
Oscar's tool ask here, so that neither offers what the other refuses."""

from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.data_rights.asker import Asker
from oc8.world import read
from oc8.world.sight import WorldSight, world_sight
from oc8.world.watch import choices
from oc8.world.watch.contract import WatchOn

_RECORD: Final = ("system_key", "target", "entity", "record_id")


@dataclass(frozen=True, slots=True)
class Wanted:
    """On the thing of `ref_id`, or on the list of `list_kind`."""

    ref_id: uuid.UUID | None
    list_kind: str | None
    #: Of a kind, and what happens.
    events: tuple[tuple[str, str], ...]
    open_only: bool = False
    #: The kind of what has to be linked, and whether it has to be open.
    link: tuple[str, bool] | None = None


@dataclass(frozen=True, slots=True)
class Place:
    choices: choices.Choices
    #: Of a thing.
    spot: read.Spot | None


async def place_of(
    db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID | None, list_kind: str | None
) -> Place | None:
    """What can be watched there. None: they see no such thing."""
    if list_kind is not None:
        return Place(await choices.on_list(db, sight, list_kind), None)
    assert ref_id is not None
    spot = await read.spot(db, sight, ref_id)
    if spot is None:
        return None
    return Place(await choices.at_thing(db, sight, spot.ref), spot)


def is_offered(wanted: Wanted, offered: choices.Choices, open_kinds: frozenset[str]) -> bool:
    events = {(one.kind, what) for one in offered.events for what in one.what}
    if not wanted.events or not set(wanted.events) <= events:
        return False
    if wanted.open_only and wanted.list_kind not in open_kinds:
        return False
    if wanted.link is None:
        return True
    kind, is_open = wanted.link
    can_be_open = {one.kind: one.has_open for one in offered.links}.get(kind)
    return can_be_open is not None and (can_be_open or not is_open)


async def is_without_own_login(
    db: AsyncSession, sight: WorldSight, wanted: Wanted, spot: read.Spot | None
) -> bool:
    """Whether they see it as well while they are away and their own login is not asked."""
    if spot is not None:
        return bool(await read.seen_without_asking(db, sight, {spot.ref.id}))
    away = await world_sight(
        db, asker=Asker("person", sight.member_id), agent=None, own_login=False
    )
    return wanted.list_kind in away.shows


def watch_on(wanted: Wanted, spot: read.Spot | None) -> WatchOn:
    link_kind, link_open = wanted.link or (None, None)
    return WatchOn.parse(
        {
            "kind": "thing" if spot is not None else "list",
            **(dict(zip(_RECORD, spot.name, strict=True)) if spot is not None else {}),
            "list_kind": wanted.list_kind,
            "open_only": wanted.open_only,
            "events": [f"{kind}:{what}" for kind, what in wanted.events],
            "link_kind": link_kind,
            "link_open": link_open,
            "since": dt.datetime.now(dt.UTC),
        }
    )


__all__ = ["Place", "Wanted", "is_offered", "is_without_own_login", "place_of", "watch_on"]
