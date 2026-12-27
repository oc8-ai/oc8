"""Writes what a member's own feeds say, for the member bound to their source."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import uuid
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, get_args

from sqlalchemy import ColumnElement, and_, delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.base import uuid7
from oc8.db.lists import one_of
from oc8.db.session import bind_member
from oc8.guardrails.addresses import normalised_address
from oc8.models.world import NAME_CHARS
from oc8.world.keys import normalise

logger = logging.getLogger(__name__)

Kind = Literal["appointment", "mail", "chat"]
Role = Literal["from", "to", "with"]

#: What is kept, and shown: by the end of an appointment and the time of a mail
#: or of the last message of a chat.
KEPT_BACK: Final = dt.timedelta(days=90)
KEPT_AHEAD: Final = dt.timedelta(days=180)
#: Times beyond these are cut to them: an appointment may say that it never ends, and not
#: every such time is one in UTC, or for the database.
_FIRST: Final = dt.datetime(1900, 1, 1, tzinfo=dt.UTC)
_LAST: Final = dt.datetime(2200, 1, 1, tzinfo=dt.UTC)
#: Of one entry: all of the largest chat Teams has. A round letter has thousands.
MOST_PEOPLE: Final = 250
#: A cut address leads elsewhere, so a longer one is left out.
_URL_CHARS: Final = 2000
#: The longest id that is kept as it is, and the longest address there can be. An index
#: takes no value of any length, and whoever sends a mail chooses the addresses in it.
_ID_CHARS: Final = 500
_MAIL_CHARS: Final = 320
#: Of the entries sent in one statement, which takes 32,767 values.
_AT_ONCE: Final = 500


@dataclass(frozen=True)
class Participant:
    mail: str | None
    name: str | None
    role: Role


@dataclass(frozen=True)
class OwnChange:
    """An entry as its system has it now."""

    #: Its id there.
    there: str
    kind: Kind
    title: str
    #: Of a chat the time of its last message. Of an all-day appointment see `contract.days`.
    starts_at: dt.datetime
    ends_at: dt.datetime | None = None
    all_day: bool = False
    place: str | None = None
    outgoing: bool = False
    thread: str | None = None
    url: str | None = None
    cancelled: bool = False
    people: Sequence[Participant] = ()


def account_of(login: m.OAuthConnection | m.Credential) -> str:
    """Whose mailbox and calendar a login opens, as people know it."""
    if isinstance(login, m.OAuthConnection):
        return login.account_label
    return str((login.field_values or {}).get("username") or "").strip() or login.name


def in_window(now: dt.datetime) -> ColumnElement[bool]:
    entry = m.WorldOwnEntry
    ends = func.coalesce(entry.ends_at, entry.starts_at)
    return and_(ends >= now - KEPT_BACK, entry.starts_at <= now + KEPT_AHEAD)


def _times(change: OwnChange) -> tuple[dt.datetime, dt.datetime | None]:
    """In UTC. Of an all-day appointment the days its times name where they were said."""
    starts, ends = change.starts_at, change.ends_at
    if starts.tzinfo is None or (ends is not None and ends.tzinfo is None):
        raise ValueError("a time without a zone")
    if change.all_day:
        first = _in_utc(starts.replace(tzinfo=dt.UTC)).date()
        after = _in_utc((ends or starts).replace(tzinfo=dt.UTC)).date()
        midnight = dt.time(tzinfo=dt.UTC)
        starts = dt.datetime.combine(first, midnight)
        ends = dt.datetime.combine(max(after, first + dt.timedelta(days=1)), midnight)
    starts = _in_utc(starts)
    ends = _in_utc(ends) if ends is not None else None
    return starts, ends if ends is not None and ends > starts else None


def _in_utc(at: dt.datetime) -> dt.datetime:
    try:
        return min(max(at.astimezone(dt.UTC), _FIRST), _LAST)
    except OverflowError:
        return _FIRST if at.year < _FIRST.year else _LAST


def _is_in_window(row: dict[str, Any], now: dt.datetime) -> bool:
    starts, ends = row["starts_at"], row["ends_at"] or row["starts_at"]
    return bool(ends >= now - KEPT_BACK and starts <= now + KEPT_AHEAD)


async def put(
    db: AsyncSession,
    source: m.WorldOwnSource,
    changes: Iterable[OwnChange],
    *,
    now: dt.datetime | None = None,
    reading: int = 0,
) -> bool:
    """Store these, the last of each id, and remove those outside the window. `source` is
    as the pass that read them claimed it, `reading` the one they came with
    (`remove_unread`). False, with nothing stored: it is gone, switched off, emptied for
    another account, or somebody else's claim.

    What a sender or a system wrote never raises: one mail would stop its feed for good.
    What cannot be kept of it is left out, alone, and counted."""
    now = now or dt.datetime.now(dt.UTC)
    last: dict[str, _Row | None] = {}
    without, nobody = 0, 0
    for change in changes:
        try:
            there = _id(change.there)
            row = _row(change)
        except (AttributeError, OverflowError, TypeError, ValueError):
            without += 1
            continue
        nobody += row.left_out
        last[there] = row if _is_in_window(row.columns, now) else None
    if not await _hold(db, source):
        return False
    if without or nobody:
        logger.warning(
            "own: source %s: %d entries and %d people left out", source.id, without, nobody
        )
    await _delete(db, source, [there for there, row in last.items() if row is None])
    kept = [row for row in last.values() if row is not None]
    for start in range(0, len(kept), _AT_ONCE):
        await _write(db, source, kept[start : start + _AT_ONCE], reading)
    return True


@dataclass(frozen=True)
class _Row:
    """An entry as it is stored."""

    columns: dict[str, Any]
    people: list[dict[str, str | None]]
    #: How many of the people are not among them.
    left_out: int


async def _hold(db: AsyncSession, source: m.WorldOwnSource) -> bool:
    """Until the transaction ends nobody empties it; or somebody has, and it is no longer
    as claimed."""
    row = m.WorldOwnSource
    await bind_member(db, source.member_id)
    held = await db.scalar(
        select(row.id)
        .where(row.id == source.id, row.account == source.account)
        .where(row.claimed_until.is_not_distinct_from(source.claimed_until))
        .where(row.state.in_(("filling", "live")))
        .with_for_update()
    )
    return held is not None


async def remove(db: AsyncSession, source: m.WorldOwnSource, there: Iterable[str]) -> None:
    """By their ids there."""
    await _delete(db, source, [_id(one) for one in there if isinstance(one, str) and one])


async def _delete(db: AsyncSession, source: m.WorldOwnSource, ids: Collection[str]) -> None:
    entry = m.WorldOwnEntry
    await bind_member(db, source.member_id)
    await db.execute(
        delete(entry)
        .where(entry.source_id == source.id, one_of(entry.there, ids))
        .execution_options(synchronize_session=False)
    )


async def remove_unread(db: AsyncSession, source: m.WorldOwnSource, reading: int) -> None:
    """What this reading of the whole feed did not bring, now that it has ended."""
    entry = m.WorldOwnEntry
    await bind_member(db, source.member_id)
    await db.execute(
        delete(entry)
        .where(entry.source_id == source.id, entry.reading != reading)
        .execution_options(synchronize_session=False)
    )


async def readings_held(
    db: AsyncSession, source: m.WorldOwnSource, now: dt.datetime
) -> frozenset[int]:
    """The readings that brought what is stored and still in the window."""
    entry = m.WorldOwnEntry
    await bind_member(db, source.member_id)
    held = select(entry.reading).where(entry.source_id == source.id, in_window(now))
    return frozenset(await db.scalars(held.distinct()))


async def _write(
    db: AsyncSession, source: m.WorldOwnSource, some: Sequence[_Row], reading: int
) -> None:
    entry, person = m.WorldOwnEntry, m.WorldOwnPerson
    whose = {"tenant_id": source.tenant_id, "member_id": source.member_id}
    whole = {"source_id": source.id, "reading": reading, **whose}
    new = pg_insert(entry).values([{"id": uuid7(), **whole, **one.columns} for one in some])
    what = ["reading", *(name for name in some[0].columns if name != "there")]
    stored = await db.execute(
        new.on_conflict_do_update(
            index_elements=[entry.source_id, entry.member_id, entry.there],
            set_={name: new.excluded[name] for name in what},
        ).returning(entry.there, entry.id)
    )
    ids: dict[str, uuid.UUID] = {there: id_ for there, id_ in stored.tuples()}
    await db.execute(
        delete(person)
        .where(one_of(person.entry_id, ids.values()))
        .execution_options(synchronize_session=False)
    )
    people = [
        {"id": uuid7(), "entry_id": ids[one.columns["there"]], **whose, **who}
        for one in some
        for who in one.people
    ]
    if people:
        await db.execute(insert(person), people)


def _id(there: str) -> str:
    """The id as it is, or a hash of it: two never become one, as they would cut or
    cleaned."""
    if not there:
        raise ValueError("no id")
    if len(there) <= _ID_CHARS and there == _clean(there):
        return there
    return "sha256:" + hashlib.sha256(there.encode("utf-8", "surrogatepass")).hexdigest()


def _row(change: OwnChange) -> _Row:
    """Raises for what is no entry."""
    if change.kind not in get_args(Kind):
        raise ValueError("no kind")
    starts, ends = _times(change)
    url, thread = _clean(change.url or ""), _clean(change.thread or "")
    people = [_person(who) for who in change.people[:MOST_PEOPLE]]
    return _Row(
        {
            "there": _id(change.there),
            "kind": change.kind,
            "title": _clean(change.title or "")[:NAME_CHARS],
            "starts_at": starts,
            "ends_at": ends,
            "all_day": bool(change.all_day),
            "place": _clean(change.place or "")[:NAME_CHARS] or None,
            "outgoing": bool(change.outgoing),
            "thread": _id(thread) if thread else None,
            "url": url if 0 < len(url) <= _URL_CHARS else None,
            "cancelled": bool(change.cancelled),
        },
        [who for who in people if who is not None],
        people.count(None),
    )


def _person(who: Participant) -> dict[str, str | None] | None:
    """None: nothing of them can be kept. An address that is none, or longer than one can
    be, is left out, and the name stays."""
    try:
        if who.role not in get_args(Role):
            return None
        name = _clean(who.name or "")[:NAME_CHARS] or None
    except (AttributeError, TypeError, ValueError):
        return None
    try:
        # Also a placeholder like `noreply@`: no record has one as its key (`world.keys`).
        mail = normalised_address(who.mail or "")
    except (AttributeError, TypeError, ValueError):
        mail = None
    if mail is not None and len(mail) > _MAIL_CHARS:
        mail = None
    domain = normalise("domain", mail.partition("@")[2]) if mail is not None else None
    return {"mail": mail, "domain": domain, "name": name, "role": who.role}


def _clean(text: str) -> str:
    """As the database takes it: a mail may hold anything."""
    return text.replace("\0", "").encode("utf-8", "replace").decode().strip()


__all__ = [
    "KEPT_AHEAD",
    "KEPT_BACK",
    "MOST_PEOPLE",
    "Kind",
    "OwnChange",
    "Participant",
    "Role",
    "account_of",
    "in_window",
    "put",
    "readings_held",
    "remove",
    "remove_unread",
]
