"""The only reader of members' own appointments, mails and chats.

It answers the member they are of, themselves or through their Oscar (`sight.themselves`),
and anybody else as if there were none, another agent of theirs too. The query asks for the
member, and so does row-level security.

What an entry has to do with the shared map is found while reading, over the records the
member may see and the fields that are open to them. That a hidden record has the address
of somebody they met is not said: not by a word, nor by what was asked."""

from __future__ import annotations

import datetime as dt
import math
import time
import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from sqlalchemy import (
    ARRAY,
    ColumnElement,
    Select,
    Text,
    and_,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.savepoints import contained
from oc8.db.session import bind_member
from oc8.world.own import OWN_MARK
from oc8.world.own.sources import not_blocked
from oc8.world.own.store import Kind, in_window
from oc8.world.paging import Place
from oc8.world.read import Marks, everything, visible_refs
from oc8.world.sight import SeenRef, WorldSight, askable, confirmed, visible
from oc8.world.things import STEPS, judged

#: One page.
MOST_ENTRIES: Final = 50
#: Of the records an entry has to do with.
MOST_THINGS: Final = 10
#: Of the records with an address, and of those with a domain, of a page that the member's
#: own login is asked about, all in one question.
_MOST_LOOKED_AT: Final = 5000
#: Of what is searched for the first that differ: each is a condition of its own.
MOST_WORDS: Final = 8
#: How long finding the entries and their people may take in the database, which holds a
#: connection meanwhile. What the map is asked about them has the limits of the map.
MOST_S: Final[float] = 4
#: What Postgres calls a statement that ran into its limit.
_CANCELLED: Final = "57014"
#: What a participant and a record can have in common. The nearer first.
_RULES: Final = ("mail", "domain")


class TooBroad(Exception):
    """The search took longer than `MOST_S`. It says nothing of what is there."""


@dataclass(frozen=True)
class OwnPerson:
    name: str | None
    mail: str | None
    role: str


@dataclass(frozen=True)
class ThingName:
    ref_id: uuid.UUID
    name: str
    kind: str


@dataclass(frozen=True)
class OwnEntry:
    id: uuid.UUID
    kind: str
    title: str
    #: Of an all-day appointment as in `models.WorldOwnEntry`: a day, not a moment.
    starts_at: dt.datetime
    ends_at: dt.datetime | None
    all_day: bool
    place: str | None
    outgoing: bool
    url: str | None
    #: The mailbox or calendar it is in.
    account: str
    people: list[OwnPerson]
    #: Records that have the address of somebody who takes part, or its domain.
    things: list[ThingName]


@dataclass(frozen=True)
class OwnFound:
    """As asked for: the latest first, or the soonest."""

    entries: list[OwnEntry]
    next: Place | None
    made_from: Marks


async def entries(
    db: AsyncSession,
    sight: WorldSight,
    *,
    member_id: uuid.UUID,
    text: str | None = None,
    ref_id: uuid.UUID | None = None,
    kinds: Collection[str] = (),
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    order: Literal["asc", "desc"] = "desc",
    after: Place | None = None,
    limit: int = MOST_ENTRIES,
    with_map: bool = True,
) -> OwnFound:
    """The appointments, mails and chats of `member_id`, who has to be the one that asks
    (`sight.themselves`). `text`: all its words are in the title, the place or the people;
    the first `MOST_WORDS` count.
    `ref_id`: with somebody of this thing; a hidden one is answered as one that is not
    there. `since`, `until`: what touches the time between, all-day ones by the days these
    are where they were said (their offset). `order`: by when they begin. `with_map`: off,
    they are told as if the map had nothing. What was cancelled is left out. Raises `TooBroad`."""
    if not sight.themselves or sight.member_id != member_id:
        return OwnFound([], None, everything(sight))
    sight.asking.steps = 1 if ref_id is None else 2 + STEPS
    entry = m.WorldOwnEntry
    fits: list[ColumnElement[bool]] = []
    thing: list[SeenRef] = []
    if ref_id is not None:
        thing = await _thing(db, sight, ref_id) if with_map else []
        fits.append(_names_one(sight, member_id, await _keys(db, thing)))
    fits += [_says(sight, member_id, word) for word in _words(text or "")]
    if kinds:
        fits.append(one_of(entry.kind, kinds))
    if since is not None:
        fits.append(_since(since))
    if until is not None:
        fits.append(_until(until))
    if after is not None:
        place, last_one = tuple_(entry.starts_at, entry.id), (after.at, after.id)
        fits.append(place > last_one if order == "asc" else place < last_one)
    limit = max(1, min(limit, MOST_ENTRIES))
    rows, people = await _rows(db, sight, member_id, fits, limit, order)
    page = rows[:limit]
    named = [who for some in people.values() for who in some]
    things = await _things(db, sight, named) if with_map else {}
    found = [
        OwnEntry(
            id=one.id,
            kind=one.kind,
            title=one.title,
            starts_at=one.starts_at,
            ends_at=one.ends_at,
            all_day=one.all_day,
            place=one.place,
            outgoing=one.outgoing,
            url=one.url,
            account=account,
            people=[OwnPerson(who.name, who.mail, who.role) for who in people[one.id]],
            things=[ThingName(ref.id, ref.name, ref.kind) for ref in _of(people[one.id], things)],
        )
        for one, account in page
    ]
    last = page[-1][0] if len(rows) > limit else None
    seen = [*thing, *(ref for one, _ in page for ref in _of(people[one.id], things))]
    if not found:
        # Nothing of theirs is told then, and of the map only about a thing.
        about_a_thing = with_map and ref_id is not None
        return OwnFound([], None, everything(sight) if about_a_thing else frozenset())
    return OwnFound(
        found,
        Place(last.starts_at, last.id) if last is not None else None,
        frozenset({OWN_MARK(member_id)}) | sight.own_marks | {ref.mark for ref in seen},
    )


async def shows_any(db: AsyncSession, sight: WorldSight, kind: Kind) -> bool:
    """Whether the asker has an entry of this kind that `entries` would show them now: only
    out of such a one they can share something. So a source that is paused will do as long
    as it has some, and one that is read but has none will not."""
    if not sight.themselves or sight.member_id is None:
        return False
    entry, source = m.WorldOwnEntry, m.WorldOwnSource
    query = (
        select(entry.id)
        .join(source, source.id == entry.source_id)
        .where(*await _shown(db, sight, sight.member_id), entry.kind == kind)
        .limit(1)
    )
    await bind_member(db, sight.member_id)
    found = await db.scalar(query)
    await bind_member(db, None)
    return found is not None


# ------------------------------------------------------------------ the member's rows


async def _shown(
    db: AsyncSession, sight: WorldSight, member_id: uuid.UUID
) -> list[ColumnElement[bool]]:
    """Which entries, joined with their sources, the member is shown at all."""
    entry, source = m.WorldOwnEntry, m.WorldOwnSource
    return [
        *_theirs(sight, member_id, entry),
        *_theirs(sight, member_id, source),
        source.state != "off",
        await not_blocked(db, sight.tenant_id),
        not_(entry.cancelled),
        in_window(dt.datetime.now(dt.UTC)),
    ]


async def _rows(
    db: AsyncSession,
    sight: WorldSight,
    member_id: uuid.UUID,
    fits: Sequence[ColumnElement[bool]],
    limit: int,
    order: Literal["asc", "desc"],
) -> tuple[list[tuple[m.WorldOwnEntry, str]], dict[uuid.UUID, list[m.WorldOwnPerson]]]:
    """The first of them and one more, if there is, and who takes part in the first."""
    entry, source = m.WorldOwnEntry, m.WorldOwnSource
    by = (entry.starts_at, entry.id)
    query = (
        select(entry, source.account)
        .join(source, source.id == entry.source_id)
        .where(*await _shown(db, sight, member_id), *fits)
        .order_by(*(by if order == "asc" else [one.desc() for one in by]))
        .limit(limit + 1)
    )
    # Its class alone is told on: the error of the database quotes what was looked for.
    try:
        # What fails in it leaves the caller's transaction, and its limit, as they were.
        async with contained(db):
            before = await db.scalar(select(func.current_setting("statement_timeout")))
            began = time.monotonic()
            await _limit(db, f"{math.ceil(MOST_S * 1000)}ms")
            await bind_member(db, member_id)
            rows = list((await db.execute(query)).tuples())
            left = MOST_S - (time.monotonic() - began)
            await _limit(db, f"{max(1, math.ceil(left * 1000))}ms")
            people = await _people(db, sight, member_id, [one.id for one, _ in rows[:limit]])
            await bind_member(db, None)
            await _limit(db, before or "0")
        return rows, people
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _CANCELLED:
            raise
    raise TooBroad


async def _limit(db: AsyncSession, most: str) -> None:
    await db.execute(select(func.set_config("statement_timeout", most, True)))


def _words(text: str) -> list[str]:
    """Without regard to case, as they are looked for."""
    return list({word.lower(): word for word in text.split()}.values())[:MOST_WORDS]


async def _people(
    db: AsyncSession, sight: WorldSight, member_id: uuid.UUID, ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, list[m.WorldOwnPerson]]:
    person = m.WorldOwnPerson
    query = (
        select(person)
        .where(*_theirs(sight, member_id, person), one_of(person.entry_id, ids))
        .order_by(person.role, func.lower(person.name), person.mail, person.id)
    )
    found: dict[uuid.UUID, list[m.WorldOwnPerson]] = defaultdict(list)
    for one in await db.scalars(query):
        found[one.entry_id].append(one)
    return found


def _theirs(
    sight: WorldSight,
    member_id: uuid.UUID,
    table: type[m.WorldOwnEntry | m.WorldOwnSource | m.WorldOwnPerson],
) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return table.tenant_id == sight.tenant_id, table.member_id == member_id


def _says(sight: WorldSight, member_id: uuid.UUID, word: str) -> ColumnElement[bool]:
    entry, person = m.WorldOwnEntry, m.WorldOwnPerson
    by_name = or_(
        person.name.icontains(word, autoescape=True), person.mail.icontains(word, autoescape=True)
    )
    named = select(person.entry_id).where(*_theirs(sight, member_id, person), by_name)
    return or_(
        entry.title.icontains(word, autoescape=True),
        entry.place.icontains(word, autoescape=True),
        entry.id.in_(named),
    )


def _names_one(
    sight: WorldSight, member_id: uuid.UUID, keys: Collection[tuple[uuid.UUID, str, str]]
) -> ColumnElement[bool]:
    """Somebody with one of these keys takes part. Without any it asks all the same."""
    person = m.WorldOwnPerson
    has = [
        one_of(getattr(person, rule), {value for _, of, value in keys if of == rule})
        for rule in _RULES
    ]
    return m.WorldOwnEntry.id.in_(
        select(person.entry_id).where(*_theirs(sight, member_id, person), or_(*has))
    )


def _since(at: dt.datetime) -> ColumnElement[bool]:
    entry = m.WorldOwnEntry
    return or_(
        and_(not_(entry.all_day), or_(entry.starts_at >= at, entry.ends_at > at)),
        and_(entry.all_day, or_(entry.starts_at >= _day(at), entry.ends_at > _day(at))),
    )


def _until(at: dt.datetime) -> ColumnElement[bool]:
    entry = m.WorldOwnEntry
    return or_(
        and_(not_(entry.all_day), entry.starts_at < at),
        and_(entry.all_day, entry.starts_at < _day(at)),
    )


def _day(at: dt.datetime) -> dt.datetime:
    """What a clock shows there, to be compared with a day."""
    return at.replace(tzinfo=dt.UTC)


# ------------------------------------------------------------------- the shared map


async def _thing(db: AsyncSession, sight: WorldSight, ref_id: uuid.UUID) -> list[SeenRef]:
    """The records of the thing, as its page has them; none if it is not to be seen."""
    seen = await visible_refs(db, sight, [ref_id])
    if ref_id not in seen:
        return []
    return (await judged(db, sight, seen.values())).thing(ref_id)


async def _keys(db: AsyncSession, refs: Collection[SeenRef]) -> list[tuple[uuid.UUID, str, str]]:
    """What a participant may share with these, as far as those fields are open."""
    key, by_id = m.WorldKey, {ref.id: ref for ref in refs}
    rows = await db.execute(
        select(key.ref_id, key.rule, key.value).where(
            one_of(key.ref_id, by_id), one_of(key.rule, _RULES)
        )
    )
    return [(id_, rule, value) for id_, rule, value in rows.tuples() if by_id[id_].tells(rule)]


async def _things(
    db: AsyncSession, sight: WorldSight, people: Collection[m.WorldOwnPerson]
) -> dict[tuple[str, str], list[SeenRef]]:
    """By rule and value the visible records that these share an open field with.

    No hidden record changes the answer, up to `_MOST_LOOKED_AT` of them for each rule and
    page: a value beyond that is left out whole, and hidden records count towards it. What
    a release shows is looked up by itself, so many for each value. What only the member's
    own login can tell of is asked for with all there are of a value or none
    (`_all_with`): were they cut, hidden ones that are
    newer would push out one they may see. Every system the member has a login to is
    asked, also about nothing, and nothing of its answer is kept: a later one that is older
    would tell that there was something to ask."""
    ref = m.WorldRef
    shared = {rule: {getattr(who, rule) for who in people} - {None} for rule in _RULES}
    free: dict[uuid.UUID, m.WorldRef] = {}
    ask: list[m.WorldRef] = []
    for rule, values in shared.items():
        first = await db.scalars(select(ref).where(ref.id.in_(_first_with(sight, rule, values))))
        free |= {one.id: one for one in first}
    if sight.own:
        ids = {id_ for rule in _RULES for id_ in await _all_with(db, sight, rule, shared[rule])}
        rows = await db.scalars(
            select(ref).where(one_of(ref.id, ids - free.keys()), askable(sight))
        )
        ask = list(rows)
    shown = await confirmed(db, sight, [*free.values(), *ask], passing=ask)
    seen = {one.id: one for one in shown}
    found: dict[tuple[str, str], list[SeenRef]] = defaultdict(list)
    for id_, rule, value in await _keys(db, seen.values()):
        found[rule, value].append(seen[id_])
    return found


def _first_with(sight: WorldSight, rule: str, values: Collection[str]) -> Select[tuple[uuid.UUID]]:
    """Of each value the first records, as an entry names them, that a release shows."""
    key, ref = m.WorldKey, m.WorldRef
    value = func.unnest(literal(sorted(values), ARRAY(Text))).table_valued("value").render_derived()
    first = (
        select(ref.id)
        .join(key, key.ref_id == ref.id)
        .where(key.tenant_id == sight.tenant_id, key.rule == rule, key.value == value.c.value)
        .where(visible(sight))
        .order_by(func.lower(ref.name), ref.id)
        .limit(MOST_THINGS)
        .correlate(value)
        .lateral()
    )
    return select(first.c.id).select_from(value.join(first, true()))


async def _all_with(
    db: AsyncSession, sight: WorldSight, rule: str, values: Collection[str]
) -> list[uuid.UUID]:
    """All records with one of these values, the rare values first, as long as they fit
    into the work of one question. A value that does not is left out whole: so many share
    it that it says little, like free mail."""
    key = m.WorldKey
    value = func.unnest(literal(sorted(values), ARRAY(Text))).table_valued("value").render_derived()
    some = (
        select(key.ref_id)
        .where(key.tenant_id == sight.tenant_id, key.rule == rule, key.value == value.c.value)
        .limit(_MOST_LOOKED_AT + 1)
        .correlate(value)
        .lateral()
    )
    query = select(value.c.value, func.array_agg(some.c.ref_id)).select_from(
        value.join(some, true())
    )
    rows = (await db.execute(query.group_by(value.c.value))).tuples().all()
    found: list[uuid.UUID] = []
    for _, ids in sorted(rows, key=lambda row: (len(row[1]), row[0])):
        if len(found) + len(ids) > _MOST_LOOKED_AT:
            break
        found += ids
    return found


def _of(
    people: Iterable[m.WorldOwnPerson], things: dict[tuple[str, str], list[SeenRef]]
) -> list[SeenRef]:
    """The first of what these have to do with: whom an address names before whose domain
    it is."""
    people = list(people)
    found: dict[uuid.UUID, SeenRef] = {}
    for rule in _RULES:
        some = {ref.id: ref for who in people for ref in things.get((rule, getattr(who, rule)), ())}
        found |= {
            ref.id: ref
            for ref in sorted(some.values(), key=lambda ref: (ref.name.lower(), ref.id))
            if ref.id not in found
        }
    return list(found.values())[:MOST_THINGS]


__all__ = [
    "MOST_ENTRIES",
    "MOST_THINGS",
    "MOST_WORDS",
    "OwnEntry",
    "OwnFound",
    "OwnPerson",
    "ThingName",
    "TooBroad",
    "entries",
    "shows_any",
]
