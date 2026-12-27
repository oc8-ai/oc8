"""`own_find`: the asker's own appointments, mails and chats, for their Oscar (`own.whose`). It is
asked, marked, fenced and cited as the tools of the map are (`world.tools`)."""

from __future__ import annotations

import datetime as dt
import re
import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.records.sources import CITE_FIELD, Source, record_key
from oc8.world.asking import AsAsked, Asked, ask_map
from oc8.world.calls import Refused, Told, ref_of, time_of, words_of, zone_of
from oc8.world.own import OWN_MARK, OWN_SYSTEM, sources
from oc8.world.own import read as own_read
from oc8.world.sight import WorldSight
from oc8.world.telling import clean, filled

_KINDS: Final = ("appointment", "mail", "chat")
#: What is asked for: more than has room.
_MOST: Final = 25
_MOST_PEOPLE: Final = 8
_MOST_NAMED: Final = 3
#: Without the account's name: also an answer that finds nothing says it (`own.read`).
_NOT_ALL_HERE: Final = {
    "filling": "An account of theirs is still being read for the first time: something may be "
    "missing here. Say so.",
    "paused": "An account of theirs is paused: what is new there is missing here. Say so, and "
    "that they find the reason under Connections.",
}


async def find(
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    arguments: Mapping[str, Any],
    *,
    with_map: bool,
) -> Asked[Told | None]:
    """`with_map`: whether the asker may open the shared map at all."""
    text, kinds = words_of(arguments.get("text")), _kinds(arguments.get("kinds"))
    ref_id = ref_of(arguments, "ref") if arguments.get("ref") else None
    zone = await zone_of(db, run)
    since = time_of(arguments.get("since"), "since", zone)
    until = time_of(arguments.get("until"), "until", zone, ends=True)
    # Of what is to come the next is meant, of all else the last.
    ahead = since is not None and since >= dt.datetime.now(dt.UTC) - dt.timedelta(days=1)

    async def own(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
        if (member_id := sight.member_id) is None:
            return None
        found = await own_read.entries(
            db,
            sight,
            member_id=member_id,
            text=text or None,
            ref_id=ref_id,
            kinds=kinds,
            since=since,
            until=until,
            order="asc" if ahead else "desc",
            limit=_MOST,
            with_map=with_map,
        )
        states = await sources.not_all_here(db, tenant_id=run.tenant_id, member_id=member_id)
        read_at = None
        if not kinds or "chat" in kinds:
            read_at = await sources.chats_read_at(db, tenant_id=run.tenant_id, member_id=member_id)
        ordered = f"Sorted by when they begin, {'the next' if ahead else 'the latest'} first."
        return Told(
            found.made_from,
            parts={"own": [_entry(one, member_id, zone) for one in found.entries]},
            more=found.next is not None,
            notes=[
                *([ordered] if found.entries else []),
                *([_as_of(read_at, zone)] if read_at is not None else []),
                *(said for state, said in _NOT_ALL_HERE.items() if state in states),
            ],
        )

    try:
        return await ask_map(db, run, agent, own, own=True)
    except own_read.TooBroad:
        raise Refused(
            "the search took too long, which says nothing of what is there. Please narrow it "
            "down: fewer or longer words, or a shorter time with `since` and `until`"
        ) from None


def _as_of(read_at: dt.datetime, zone: dt.tzinfo) -> str:
    at = read_at.astimezone(zone).isoformat(timespec="minutes")
    return (
        f"Chats are not read all the time: their list is from {at}. Say so when it matters "
        "whether there is something newer."
    )


def _kinds(raw: Any) -> list[str]:
    some = raw if isinstance(raw, list) else [raw]
    said = [word for one in some[:20] for word in re.findall(r"\w+", words_of(one).lower())]
    kinds = [word.removesuffix("s") for word in said]
    if not set(kinds) <= set(_KINDS):
        raise Refused(f"`kinds` takes only these: {', '.join(_KINDS)}")
    return kinds


def _entry(one: own_read.OwnEntry, member_id: uuid.UUID, zone: dt.tzinfo) -> dict[str, Any]:
    title = clean(one.title)
    people = [
        filled(name=clean(who.name), mail=clean(who.mail), role=who.role) for who in one.people
    ]
    return filled(
        kind=one.kind,
        title=title,
        **_when(one, zone),
        place=clean(one.place),
        sent_by_them=one.outgoing or None,
        people=people[:_MOST_PEOPLE],
        more_people=len(people) > _MOST_PEOPLE or None,
        account=clean(one.account),
        things=[
            {"ref": str(ref.ref_id), "kind": ref.kind, "name": clean(ref.name)}
            for ref in one.things
        ],
        **{
            CITE_FIELD: Source(
                record_key(OWN_SYSTEM, str(member_id), one.kind, str(one.id)),
                title or (_names(one) if one.kind == "chat" else "") or one.kind,
                one.url or "",
                clean(one.account),
                frozenset({OWN_MARK(member_id)}),
                bool(title),
            )
        },
    )


def _names(one: own_read.OwnEntry) -> str:
    """What a chat without a topic goes by."""
    named = [clean(who.name) or clean(who.mail) for who in one.people]
    return ", ".join([name for name in named if name][:_MOST_NAMED])


def _when(one: own_read.OwnEntry, zone: dt.tzinfo) -> dict[str, Any]:
    if not one.all_day:
        ends = one.ends_at.astimezone(zone) if one.ends_at else None
        return {
            "at": one.starts_at.astimezone(zone).isoformat(timespec="minutes"),
            "until": ends.isoformat(timespec="minutes") if ends else None,
        }
    # Days, which are the same everywhere. It ends as the day after its last begins.
    first = one.starts_at.astimezone(dt.UTC).date()
    after = one.ends_at.astimezone(dt.UTC).date() if one.ends_at else first
    last = max(first, after - dt.timedelta(days=1))
    return {"day": str(first), "last_day": str(last) if last > first else None}


__all__ = ["find"]
