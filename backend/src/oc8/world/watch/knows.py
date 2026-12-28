"""Whether a member may know of what happened at something they watch, asked anew each time.
The one place that decides it (`may_know`): for their page and before they are told.

By the way the pages of the map read (`world.read`), as this member sees it now: the record
it happened to, the thing watched and how the two hang together, all that a link condition
rests on (`watch.rights`), and what the event itself holds. What is hidden from them is left
out by the database and never counted: neither what is said nor how long it takes, nor what
the systems are asked, tells how much of it there is."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.data_rights.asker import Asker
from oc8.data_rights.releases import live_member
from oc8.world import read
from oc8.world.looks import looked
from oc8.world.sight import SeenRef, WorldSight, world_sight
from oc8.world.things import judged
from oc8.world.watch.around import systems_of
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.rights import Needed, OneThing, needed, shown_to

#: "no": they may not, or it is gone. "unknown": a system that may show it is silent, or shows
#: more than was read. Neither is told; only the latter is asked again. Else the record it
#: happened to, as they see it.
Answer = SeenRef | Literal["no", "unknown"]


async def sight_while_away(
    db: AsyncSession, member_id: uuid.UUID, *, own_login: bool, by_token: bool = True
) -> WorldSight | None:
    """What the member sees of the map while they are not there. `own_login`: they said of
    the watch that theirs may be used. None: they left, or may not look at the map.

    Their role is the one their last sign-in had. That is good enough for a notice that says
    nothing of what is new, as for all other notices: the news are asked about again when
    they open them. Not good enough to start an agent: `by_token` false."""
    member = await live_member(db, member_id)
    if member is None:
        return None
    authority = await authority_for_member(
        db, member, token_role=member.last_token_role if by_token else None
    )
    if perm(WORLD, VIEW) not in authority.tenant_wide:
        return None
    sight = await world_sight(db, asker=Asker("person", member_id), agent=None, own_login=own_login)
    sight.asking.spares_refused = True
    # What a page was told minutes ago is no reason to drop something for good.
    sight.asking.no_cache = True
    return sight


async def seen_by(db: AsyncSession, sight: WorldSight, ons: Collection[WatchOn]) -> WorldSight:
    """The sight for a question about these watches: no other system is asked."""
    await looked(db, sight)
    about = set[uuid.UUID]().union(*(systems_of(sight, on) for on in ons))
    return replace(sight, own={id_: own for id_, own in sight.own.items() if id_ in about})


def is_login_refused(sight: WorldSight, on: WatchOn) -> bool:
    """`sight`: of `seen_by`, or one a record was read with."""
    return bool(systems_of(sight, on) & sight.refused)


async def may_know(
    db: AsyncSession,
    sight: WorldSight,
    ons: Collection[WatchOn],
    hits: Sequence[tuple[WatchOn, uuid.UUID]],
) -> list[Answer]:
    """For each hit, of its watch and the id of its event. `ons`: all watches that are asked
    about, also those without a hit: how often a system is asked hangs on them alone.
    `sight`: of the member who asks themselves, or `sight_while_away`; it says who they are
    and whether their own login is asked. Or of an agent whose work nobody asked for. One
    question for all: `db` must not have written anything."""
    if sight.member_id is None and sight.department_id is None:
        return ["no"] * len(hits)
    shown = await shown_to(db, sight, ons, hits)
    sight = shown.sight
    # Never cut: what may be hidden of it are the records and the things themselves. Also of
    # what is not readable: to leave it out here would tell by the time that it is there.
    wanted = await needed(db, sight.tenant_id, hits, shown=shown)
    refs = {id_ for one in wanted if one is not None for id_ in one.refs()}
    seen = await read.visible_refs(db, sight, refs)
    one_thing = await _one_thing(db, sight, wanted, seen)
    # Read last, when all is asked. Nothing is refused for good while that is in doubt.
    unsure = {on for on in ons if shown.is_unsure_of(on)}
    return [
        (one is not None and id_ in shown.events and _shown(one, seen, one_thing))
        or ("unknown" if on in unsure else "no")
        for one, (on, id_) in zip(wanted, hits, strict=True)
    ]


async def _one_thing(
    db: AsyncSession,
    sight: WorldSight,
    asked: Collection[Needed | None],
    seen: Mapping[uuid.UUID, SeenRef],
) -> OneThing:
    """What is one thing for them."""
    ids = {id_ for one in asked if one is not None for id_ in one.judged()} & seen.keys()
    around = await judged(db, sight, [seen[id_] for id_ in sorted(ids)])
    whole = {id_: {one.id for one in around.thing(id_)} for id_ in ids}
    return lambda a, b: b in whole.get(a, ())


def _shown(asked: Needed, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> SeenRef | None:
    """Two connections may read the record, and they see it by one of them."""
    for id_ in asked.record:
        if replace(asked, record=(id_,)).holds(seen, one_thing):
            return seen[id_]
    return None


__all__ = ["Answer", "is_login_refused", "may_know", "seen_by", "sight_while_away"]
