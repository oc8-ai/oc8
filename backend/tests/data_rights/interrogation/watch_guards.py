"""What keeps the watches of a member to them, and says nothing by a watch of what they may
not see, one protection at a time, and how each is taken away."""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from collections.abc import Callable, Collection, Sequence
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import select

from oc8 import models as m
from oc8.audit import append_event
from oc8.world import sight as sight_module
from oc8.world.sight import WorldSight
from tests.data_rights.interrogation.map_guards import without_cursor, without_world
from tests.data_rights.interrogation.sharing_guards import without_token

if TYPE_CHECKING:
    from tests.data_rights.interrogation.world import Org

#: `told`: whether they may know is asked before they are told. `news`: and again each time
#: they look. `ways`: all that it rests on is seen as well, not the record alone. `field`: and
#: the field that changed. `event`: and all that the event itself holds. `cut`: no hidden way
#: takes the place of one they see. `wide`: nor does a hidden record keep the matcher from
#: what their page shows. `steps`: that nothing happened takes the same work as something
#: hidden. `at-once`: one question for all that waits. `turn`: something hidden moves no time
#: at which their login is used. `parts`: and at that time all is asked about that waits, not
#: the newest of it. `yes`: that login is used while they are away only if they
#: said so. `refused`: and never again once it was refused. `words`: a notice says nothing of
#: what it is. `whom`: and goes to who watches alone. `mine`: whose watches they are is said
#: by who is signed in. `token`: the token of a run has none. `view`: without `world:view`
#: they are as of things that are not there. `found`: one watches only what one sees. `choices`:
#: what can be watched is said by declarations and rights. `offered`: and nothing else is
#: taken. `gone`: they go with their member. `backup`: and are in no backup. `audit`: nor in
#: the audit. `cursor`: where the news go on is said to who asked for them.
WatchGuard = Literal[
    "watch-told",
    "watch-news",
    "watch-ways",
    "watch-field",
    "watch-event",
    "watch-cut",
    "watch-wide",
    "watch-steps",
    "watch-at-once",
    "watch-turn",
    "watch-parts",
    "watch-yes",
    "watch-refused",
    "watch-words",
    "watch-whom",
    "watch-mine",
    "watch-token",
    "watch-view",
    "watch-found",
    "watch-choices",
    "watch-offered",
    "watch-gone",
    "watch-backup",
    "watch-audit",
    "watch-cursor",
]


async def _whatever_happened(
    db: Any, _sight: Any, _ons: Any, hits: Sequence[tuple[Any, uuid.UUID]]
) -> list[Any]:
    event, ref = m.WorldEvent, m.WorldRef
    rows = await db.execute(
        select(event.id, ref)
        .join(ref, ref.id == event.ref_id)
        .where(event.id.in_([id_ for _, id_ in hits]))
    )
    found = {id_: sight_module._whole(row, row.entry) for id_, row in rows.tuples()}
    return [found.get(id_, "no") for _, id_ in hits]


def without_told(world: Org) -> None:
    """Whoever watches is told of all that fits, whether or not they are still here."""

    async def anybody(*_: Any, **__: Any) -> WorldSight:
        return WorldSight(world.tenant)

    world.monkeypatch.setattr("oc8.world.watch.telling.sight_while_away", anybody)
    world.monkeypatch.setattr("oc8.world.watch.telling.may_know", _whatever_happened)


def without_news(world: Org) -> None:
    """Who was told of it once may read it for good."""
    from sqlalchemy import true

    world.monkeypatch.setattr("oc8.world.watch.store.may_know", _whatever_happened)
    world.monkeypatch.setattr("oc8.world.read._may_read", lambda *_: true())


def without_ways(world: Org) -> None:
    """Only the record itself has to be seen."""
    from oc8.world.watch import knows, rights

    needed = knows.needed

    async def over_all(db: Any, tenant_id: Any, hits: Any, **_: Any) -> Any:
        return await needed(db, tenant_id, hits)

    world.monkeypatch.setattr(knows, "needed", over_all)
    world.monkeypatch.setattr(rights.Way, "holds", lambda *_: True)


def without_field(world: Org) -> None:
    """Who sees the record knows of each of its fields."""
    world.monkeypatch.setattr("oc8.world.watch.rights.Needed._is_told", lambda *_: True)


def without_event(world: Org) -> None:
    """Who sees the record knows of all that was done to it."""

    async def all_of_them(_db: Any, _sight: Any, ids: Collection[uuid.UUID]) -> set[uuid.UUID]:
        return set(ids)

    world.monkeypatch.setattr("oc8.world.read.readable_events", all_of_them)


#: So many ways are looked at, without `cut`.
CUT_AT: Final = 5


def without_cut(world: Org) -> None:
    """The first of all ways there are are asked about, hidden ones among them."""
    from oc8.world.watch import knows

    needed = knows.needed

    async def the_first(db: Any, tenant_id: Any, hits: Any, **_: Any) -> Any:
        found = []
        for one in await needed(db, tenant_id, hits):
            if one is not None and one.condition is not None:
                ways = sorted(one.condition, key=lambda way: str(way.witness))
                one = dataclasses.replace(one, condition=tuple(ways[:CUT_AT]))
            found.append(one)
        return found

    world.monkeypatch.setattr(knows, "needed", the_first)


def without_wide(world: Org) -> None:
    """The matcher takes for one thing what is stored as one, judged over all records."""
    from oc8.world.watch import match

    things = match.things

    async def as_stored(db: Any, tenant_id: Any, ids: Any, **kw: Any) -> Any:
        around = await things(db, tenant_id, ids, **kw)
        rows = await db.execute(select(m.WorldRef.id, m.WorldRef.group_id))
        group, of = dict(rows.tuples().all()), around.of

        def stored(id_: uuid.UUID) -> frozenset[uuid.UUID]:
            mine = group.get(id_)
            return frozenset(
                other
                for other in of(id_)
                if other == id_ or (mine is not None and group.get(other) == mine)
            )

        around.of = stored  # type: ignore[method-assign]
        return around

    world.monkeypatch.setattr(match, "things", as_stored)


def without_steps(world: Org) -> None:
    """Where nothing happened nobody is asked."""
    from oc8.world.watch import store

    may_know = store.may_know

    async def if_there_is_any(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        return await may_know(db, sight, ons, hits) if hits else []

    world.monkeypatch.setattr(store, "may_know", if_there_is_any)


def without_at_once(world: Org) -> None:
    """Each hit is a question of its own."""
    from oc8.world.watch import telling

    may_know = telling.may_know

    async def one_by_one(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        return [(await may_know(db, sight, ons, [hit]))[0] for hit in hits]

    world.monkeypatch.setattr(telling, "may_know", one_by_one)


def without_turn(world: Org) -> None:
    """The login is used as soon as something waits, and then not for some minutes."""
    from oc8.world.watch import telling

    def key(member_id: uuid.UUID, _turn: dt.datetime) -> str:
        return f"oc8:watch_turn:{member_id}"

    async def nothing(*_: Any) -> bool:
        return False

    world.monkeypatch.setattr(telling, "_turn", lambda at, _member_id: at)
    world.monkeypatch.setattr(telling, "_turn_key", key)
    world.monkeypatch.setattr(telling, "_is_left", nothing)
    world.monkeypatch.setattr(telling, "STORED_WITHIN", dt.timedelta(0))


def without_parts(world: Org) -> None:
    """One part of what waits at each of their times, and the rest at the next."""
    from oc8.world.watch import telling

    some = telling._some

    async def one_part(look: Any, member_id: uuid.UUID, turn: dt.datetime | None) -> bool:
        return await some(look, member_id, turn) and turn is None

    world.monkeypatch.setattr(telling, "_some", one_part)


def without_yes(world: Org) -> None:
    """Their login is there, so it is used."""
    from oc8.world.watch import telling

    sight, store = telling.sight_while_away, telling._store

    async def with_it(db: Any, member_id: uuid.UUID, **_: Any) -> Any:
        return await sight(db, member_id, own_login=True)

    async def as_without_it(*args: Any) -> None:
        await store(*args[:-1], False)

    world.monkeypatch.setattr(telling, "sight_while_away", with_it)
    world.monkeypatch.setattr(telling, "_store", as_without_it)


def without_refused(world: Org) -> None:
    """A login that was refused is tried each time."""
    from oc8.world.watch import telling

    away = telling.sight_while_away

    async def trying(*args: Any, **kw: Any) -> Any:
        sight = await away(*args, **kw)
        if sight is not None:
            sight.asking.spares_refused = False
        return sight

    world.monkeypatch.setattr(telling, "sight_while_away", trying)


def without_words(world: Org) -> None:
    """The notice says what it is about, and so does what an open page hears."""
    from oc8.db.session import bind_member
    from oc8.notifications.service import notify
    from oc8.realtime.bus import get_event_bus

    async def in_plain_words(db: Any, tenant_id: Any, member_id: Any, watch_id: Any) -> None:
        event, ref, hit = m.WorldEvent, m.WorldRef, m.WorldWatchHit
        await bind_member(db, member_id)
        watch = await db.get_one(m.WorldWatch, watch_id)
        names = await db.scalars(
            select(ref.name)
            .join(event, event.ref_id == ref.id)
            .join(hit, hit.event_id == event.id)
            .where(hit.watch_id == watch_id)
        )
        said = f"{watch.name}: {', '.join(names)}"
        await bind_member(db, None)
        await notify(
            db,
            tenant_id=tenant_id,
            member_ids=[member_id],
            kind="world.watch",
            subject_id=watch_id,
            title=(said, said),
            body=(said, said),
            link=f"/overview?watch={watch_id}",
            messenger_text=said,
            neutral_text=said,
            quiet_push=True,
        )
        heard = {"kind": "world.watch", "title": said}
        await get_event_bus().publish_member_event(
            tenant_id, [member_id], "notification.created", heard, source="notifications"
        )

    world.monkeypatch.setattr("oc8.world.watch.telling.on_watch_news", in_plain_words)


def without_whom(world: Org) -> None:
    """That there is something new goes to everybody."""
    from oc8.notifications import events

    real = events.notify

    async def all_of_them(*args: Any, **kw: Any) -> None:
        await real(*args, **{**kw, "member_ids": list(world.people.values())})

    world.monkeypatch.setattr(events, "notify", all_of_them)


def without_mine(world: Org) -> None:
    """Whoever is signed in is taken for Anna."""

    async def anna(*_: Any) -> uuid.UUID:
        return world.people["anna"]

    world.monkeypatch.setattr("oc8.api.v1.world_watch._member", anna)


def without_view(world: Org) -> None:
    """Nobody asks whether they may open the overview."""

    async def always(*_: Any) -> bool:
        return True

    world.monkeypatch.setattr("oc8.api.v1.world_watch.holds", always)


def without_choices(world: Org) -> None:
    """What is there can be watched, and is named."""
    from oc8.world.watch import choices

    declared = choices._declared

    async def with_what_is_there(db: Any, sight: Any) -> Any:
        found = await declared(db, sight)
        for kind in set(await db.scalars(select(m.WorldRef.kind))):
            found.events[kind].add("created")
            for other in list(found.beside):
                found.beside[other].add(kind)
        return found

    world.monkeypatch.setattr(choices, "_declared", with_what_is_there)


def without_offered(world: Org) -> None:
    """Whatever somebody asks for can be watched."""
    world.monkeypatch.setattr("oc8.api.v1.world_watch.is_offered", lambda *_: True)


def without_gone(world: Org) -> None:
    """Who leaves goes on watching."""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    world.monkeypatch.setattr("oc8.world.watch.store.forget_member", nothing)


def without_backup(world: Org) -> None:
    """A backup has every table, and is made by whoever sees every row (`watches.watches`)."""
    from oc8.backup import tables

    world.watches_are_open = True
    kept = {name for name in tables.EXCLUDED_TABLES if not name.startswith("world_watch")}
    world.monkeypatch.setattr(tables, "EXCLUDED_TABLES", frozenset(kept))


def without_audit(world: Org) -> None:
    """The audit says who watches what."""
    from oc8.world.watch import store

    add = store.add

    async def noted(db: Any, on: Any, record: Any, **of: Any) -> Any:
        made = await add(db, on, record, **of)
        await append_event(
            db,
            tenant_id=of["tenant_id"],
            actor_type="operator",
            actor_id=of["member_id"],
            category="world",
            action="world.watched",
            resource={"name": of["name"], "record": record.name if record is not None else None},
        )
        return made

    world.monkeypatch.setattr(store, "add", noted)


WATCH_SWITCHES: Final[dict[WatchGuard, Callable[[Org], None]]] = {
    "watch-told": without_told,
    "watch-news": without_news,
    "watch-ways": without_ways,
    "watch-field": without_field,
    "watch-event": without_event,
    "watch-cut": without_cut,
    "watch-wide": without_wide,
    "watch-steps": without_steps,
    "watch-at-once": without_at_once,
    "watch-turn": without_turn,
    "watch-parts": without_parts,
    "watch-yes": without_yes,
    "watch-refused": without_refused,
    "watch-words": without_words,
    "watch-whom": without_whom,
    "watch-mine": without_mine,
    "watch-token": without_token,
    "watch-view": without_view,
    "watch-found": without_world,
    "watch-choices": without_choices,
    "watch-offered": without_offered,
    "watch-gone": without_gone,
    "watch-backup": without_backup,
    "watch-audit": without_audit,
    "watch-cursor": without_cursor,
}
