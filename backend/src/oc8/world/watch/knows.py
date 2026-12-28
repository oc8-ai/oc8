"""Whether a member may know of what happened at something they watch, asked anew each time.
The one place that decides it (`may_know`): for their page and before they are told.

By the way the pages of the map read (`world.read`), as this member sees it now: the record
it happened to, the thing watched and how the two hang together, all that a link condition
rests on (`watch.rights`), and what the event itself holds."""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import VIEW, WORLD, perm
from oc8.data_rights.asker import Asker
from oc8.data_rights.releases import live_member
from oc8.world import read
from oc8.world.looks import looked
from oc8.world.sight import SeenRef, WorldSight, world_sight
from oc8.world.things import STEPS, judged
from oc8.world.watch.contract import WatchOn
from oc8.world.watch.rights import Needed, OneThing, Way, needed

#: "no": they may not, or it is gone. "unknown": a system that may show it is silent, or
#: there was too much to ask about. Neither is told; only the latter is asked again. Else
#: the record it happened to, as they see it.
Answer = SeenRef | Literal["no", "unknown"]

#: A customer may have thousands of ways to a link condition, such as "has an invoice", and
#: one that is seen is enough. So many are looked through for what releases show, in parts
#: of so many. What only the own login shows is asked for in one question, whatever there
#: is: more of them for more ways would tell by their time how much is hidden. That has so
#: many ways, of all conditions together.
MOST_WAYS: Final = 3000
_PART: Final = 300
MOST_ASKED_WAYS: Final = 1000
#: Of those that releases show so many are kept: one that is seen may still not be open.
_ENOUGH: Final = 20


async def sight_while_away(
    db: AsyncSession, member_id: uuid.UUID, *, own_login: bool
) -> WorldSight | None:
    """What the member sees of the map while they are not there. `own_login`: they said of
    the watch that theirs may be used. None: they left, or may not look at the map."""
    member = await live_member(db, member_id)
    if member is None:
        return None
    authority = await authority_for_member(db, member, token_role=member.last_token_role)
    if perm(WORLD, VIEW) not in authority.tenant_wide:
        return None
    return await world_sight(db, asker=Asker("person", member_id), agent=None, own_login=own_login)


async def may_know(
    db: AsyncSession, sight: WorldSight, hits: Sequence[tuple[WatchOn, uuid.UUID]]
) -> list[Answer]:
    """For each hit, of its watch and the id of its event. `sight`: of the member who asks
    themselves, or `sight_while_away`; it says who they are and whether their own login is
    asked. One question for all: `db` must not have written anything."""
    if sight.member_id is None:
        return ["no"] * len(hits)
    sight.asking.steps = 1 + STEPS
    await looked(db, sight)
    readable = await read.readable_events(db, sight, {id_ for _, id_ in hits})
    asked = [
        one if id_ in readable else None
        for one, (_, id_) in zip(await needed(db, sight.tenant_id, hits), hits, strict=True)
    ]
    # Hits of one condition share its ways: by which they are, as there may be thousands.
    conditions = {id(one.condition): one.condition for one in asked if one and one.condition}
    kept = await _to_ask(db, sight, conditions)
    fewer = [
        replace(one, condition=kept[id(one.condition)].ways) if one and one.condition else one
        for one in asked
    ]
    refs = {id_ for one in fewer if one is not None for id_ in one.refs()}
    # Also where nothing is left to ask about: the time tells nothing then.
    seen = await read.visible_refs(db, sight, refs)
    one_thing = await _one_thing(db, sight, fewer, seen)
    answers: list[Answer] = []
    for whole, one in zip(asked, fewer, strict=True):
        if whole is None or one is None:
            answers.append("no")
        elif (ref := _shown(one, seen, one_thing)) is not None:
            answers.append(ref)
        else:
            is_cut = bool(whole.condition) and kept[id(whole.condition)].is_cut
            answers.append("unknown" if sight.silent or is_cut else "no")
    return answers


@dataclass(frozen=True)
class _Kept:
    ways: tuple[Way, ...]
    #: Among those left out may be one that they see.
    is_cut: bool


async def _to_ask(
    db: AsyncSession, sight: WorldSight, conditions: Mapping[int, tuple[Way, ...]]
) -> dict[int, _Kept]:
    """Of each condition the ways worth asking about."""
    share = max(1, MOST_ASKED_WAYS // max(1, len(conditions)))
    return {n: await _some(db, sight, ways, share) for n, ways in conditions.items()}


async def _some(db: AsyncSession, sight: WorldSight, ways: tuple[Way, ...], share: int) -> _Kept:
    if len(ways) <= min(share, _PART):
        return _Kept(ways, False)
    shown, rest = list[Way](), list[Way]()
    looked_through = 0
    for start in range(0, min(len(ways), MOST_WAYS), _PART):
        part = ways[start : start + _PART]
        looked_through += len(part)
        ids = {id_ for way in part for id_ in way.sees}
        free = await read.seen_without_asking(db, sight, ids)
        for way in part:
            (shown if way.sees <= free else rest).append(way)
        if len(shown) >= min(_ENOUGH, share):
            break
    kept = shown[: min(_ENOUGH, share)]
    is_cut = looked_through < len(ways) or len(kept) < len(shown)
    if sight.own:
        others = rest[: share - len(kept)]
        kept, is_cut = [*kept, *others], is_cut or len(others) < len(rest)
    return _Kept(tuple(kept), is_cut)


async def _one_thing(
    db: AsyncSession,
    sight: WorldSight,
    asked: Sequence[Needed | None],
    seen: Mapping[uuid.UUID, SeenRef],
) -> OneThing:
    """What is one thing for them."""
    ids = {
        id_
        for one in asked
        if one is not None
        for way in _ways(one)
        for a, b in way.one_thing
        if a != b and a in seen and b in seen
        for id_ in (a, b)
    }
    around = await judged(db, sight, [seen[id_] for id_ in sorted(ids)])
    whole = {id_: {one.id for one in around.thing(id_)} for id_ in ids}
    return lambda a, b: b in whole.get(a, ())


def _ways(asked: Needed) -> Iterator[Way]:
    yield from asked.condition or ()
    for ways in (asked.belongs or {}).values():
        yield from ways


def _shown(asked: Needed, seen: Mapping[uuid.UUID, SeenRef], one_thing: OneThing) -> SeenRef | None:
    """Two connections may read the record, and they see it by one of them."""
    for id_ in asked.record:
        if replace(asked, record=(id_,)).holds(seen, one_thing):
            return seen[id_]
    return None


__all__ = ["MOST_ASKED_WAYS", "MOST_WAYS", "Answer", "may_know", "sight_while_away"]
