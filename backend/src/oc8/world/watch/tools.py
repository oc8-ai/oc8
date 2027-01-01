"""`world_watch`: what Oscar does for a member with what they watch. He lists it, and for a
new watch or the end of one he prepares a card. He stores nothing: the button on the card
is the member's own request to the page's routes, which check all of it again. It is asked,
marked and fenced as the tools of the map are (`world.tools`)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.ids import uuid_or_none
from oc8.world import read
from oc8.world.asking import AsAsked, Asked, ask_map
from oc8.world.calls import Refused, Told, ref_of, told_time, words_of
from oc8.world.own import OWN_MARK
from oc8.world.sight import WorldSight
from oc8.world.telling import clean, filled
from oc8.world.watch import store
from oc8.world.watch.wanted import Wanted, is_offered, is_without_own_login, place_of

CARD: Final = "watch_card"
_DOES: Final = ("list", "choices", "create", "end")
_ON_THE_PAGE: Final = "“My watches” in the company overview"
_NOT_YET: Final = (
    "The person now sees a card. {nothing} yet: only their button on it does that. Ask them to "
    "look at it, and do not say that it is done."
)


async def answer(
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    arguments: Mapping[str, Any],
) -> Asked[Told | None]:
    from oc8.connections.causal import rights_door  # it reaches modules that import the map

    do = words_of(arguments.get("do"))
    if do not in _DOES:
        raise Refused(f"`do` takes only these: {', '.join(_DOES)}")
    if do in ("create", "end") and await rights_door(db, run) != "web":
        raise Refused(
            "there is no card in a messenger. The person does it in the web chat, or on the "
            f"page: a watch starts at the thing or the list there, and ends in {_ON_THE_PAGE}"
        )
    if do == "list":
        return await ask_map(db, run, agent, _list)
    if do == "end":
        return await _end(db, run, agent, ref_of(arguments, "watch"))
    return await _at_a_place(db, run, agent, _wanted(arguments), creates=do == "create")


# ------------------------------------------------------------------- what there is


async def _list(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
    if (found := await _theirs(db, sight)) is None:
        return None
    return Told(
        _marks(sight),
        parts={"watches": [_entry(one) for one in found]},
        rest=lambda _: f"The rest is in {_ON_THE_PAGE}.",
        notes=_said_of(found),
    )


async def _end(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, watch_id: uuid.UUID
) -> Asked[Told | None]:
    async def one_of_theirs(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
        # Somebody else's is not among them, as one there is not.
        found = [one for one in await _theirs(db, sight) or [] if one.id == watch_id]
        if not found:
            return None
        return Told(
            _marks(sight),
            parts={"watches": [_entry(one) for one in found]},
            notes=[_NOT_YET.format(nothing="Nothing has ended")],
            card=_card(do="end", watchId=str(watch_id)),
        )

    return await ask_map(db, run, agent, one_of_theirs)


async def _theirs(db: AsyncSession, sight: WorldSight) -> list[store.Watch] | None:
    if sight.member_id is None:
        return None
    sight.asking.spares_refused = True
    return await store.listed(db, sight, tenant_id=sight.tenant_id, member_id=sight.member_id)


def _marks(sight: WorldSight) -> read.Marks:
    """Also theirs alone: that they watch it is nobody else's business."""
    assert sight.member_id is not None
    return read.everything(sight) | {OWN_MARK(sight.member_id)}


def _entry(one: store.Watch) -> dict[str, Any]:
    link = one.link
    return filled(
        watch=str(one.id),
        on=_thing(one.on.record) if one.on.record is not None else None,
        list_kind=one.on.list_kind,
        open_only=one.open_only or None,
        events=[{"kind": event.kind, "what": event.what} for event in one.events],
        only_while_linked={"kind": link.kind, "open": link.open} if link is not None else None,
        called=clean(one.name),
        state=one.state,
        news_since=told_time(one.new_since) if one.new_since else None,
        starts_agent=_agent(one.agent) if one.agent is not None else None,
        rests=one.agent_rests,
        by_own_login=one.own_login or None,
        own_login_refused=one.own_login_refused or None,
    )


def _agent(one: store.Named) -> str | None:
    return clean(one.name) if one.name is not None else "one they can no longer see"


def _thing(card: read.Card) -> dict[str, Any]:
    return filled(ref=str(card.ref_id), kind=card.kind, name=clean(card.name))


def _said_of(found: list[store.Watch]) -> list[str]:
    if not found:
        return ["They watch nothing."]
    notes = [f"What happened at one is in {_ON_THE_PAGE}."]
    if any(one.state == "nothing_found" for one in found):
        notes.append(
            "nothing_found: it is gone, or they may no longer see it. Which, is not known."
        )
    return notes


# ----------------------------------------------------------------------- a new one


def _wanted(arguments: Mapping[str, Any]) -> Wanted:
    """Only choices are read, so no word of the conversation gets into a watch."""
    ref_id = uuid_or_none(arguments.get("ref"))
    list_kind = words_of(arguments.get("list_kind")) or None
    if arguments.get("ref") and ref_id is None:
        ref_of(arguments, "ref")  # says so
    if (ref_id is None) == (list_kind is None):
        raise Refused("it takes either `ref` or `list_kind`")
    raw = arguments.get("events")
    some = [one for one in raw if isinstance(one, Mapping)] if isinstance(raw, list) else []
    if isinstance(raw, list) and len(some) != len(raw):
        raise Refused("each of `events` has a `kind` and a `what`")
    events = [(words_of(one.get("kind")), words_of(one.get("what"))) for one in some]
    link = arguments.get("link")
    if link is not None and not isinstance(link, Mapping):
        raise Refused("`link` has a `kind`, and `open` if it has to be open")
    return Wanted(
        ref_id,
        list_kind,
        tuple(dict.fromkeys(events)),
        open_only=arguments.get("open_only") is True,
        link=(words_of(link.get("kind")), link.get("open") is True) if link else None,
    )


async def _at_a_place(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, wanted: Wanted, *, creates: bool
) -> Asked[Told | None]:
    async def there(db: AsyncSession, sight: WorldSight, _: AsAsked) -> Told | None:
        if sight.member_id is None:
            return None
        sight.asking.spares_refused = True
        place = await place_of(db, sight, wanted.ref_id, wanted.list_kind)
        if place is None:
            return None
        # Of a new one as of those there are: what they watch is nobody else's business.
        made_from = _marks(sight) if creates else read.everything(sight)
        head: dict[str, Any] = {}
        if place.spot is not None:
            head = {"on": _thing(place.spot.card)}
        if not creates:
            return Told(
                made_from,
                head=head,
                parts={
                    "events": [
                        {"kind": one.kind, "what": one.what} for one in place.choices.events
                    ],
                    "can_be_linked": [
                        {"kind": one.kind, "can_be_open": one.has_open}
                        for one in place.choices.links
                    ],
                },
            )

        def no(why: str) -> Told:
            return Told(made_from, head=head, notes=[f"There is no card: {why}"])

        if not is_offered(wanted, place.choices, sight.can_be_open):
            return no("not all of this can be watched there. `choices` says what can.")
        if not await is_without_own_login(db, sight, wanted, place.spot):
            return no(
                "they see this only through their own login, which is not used while they are "
                "away unless they allow it. They set such a watch up on the page there, with "
                "the tick for their own login."
            )
        if await store.has_no_room(db, tenant_id=sight.tenant_id, member_id=sight.member_id):
            return no(
                f"they have as many watches as they can. They end one first, in {_ON_THE_PAGE}."
            )
        # A list has nothing else to say, and an empty answer would read as nothing found.
        return Told(
            made_from,
            head=head or {"list_kind": wanted.list_kind},
            notes=[_NOT_YET.format(nothing="Nothing is watched")],
            card=_card_of(wanted),
        )

    return await ask_map(db, run, agent, there)


def _card_of(wanted: Wanted) -> dict[str, Any]:
    link = wanted.link
    where: dict[str, Any] = {"refId": str(wanted.ref_id)}
    if wanted.list_kind is not None:
        where = {"listKind": wanted.list_kind, "openOnly": wanted.open_only}
    return _card(
        do="create",
        **where,
        events=[{"kind": kind, "what": what} for kind, what in wanted.events],
        link={"kind": link[0], "open": link[1]} if link is not None else None,
    )


def _card(**props: Any) -> dict[str, Any]:
    """As the body of the page's request has it. It names nothing: the app shows the member
    what they may see then."""
    return {"component_key": CARD, "props": props}


__all__ = ["CARD", "answer"]
