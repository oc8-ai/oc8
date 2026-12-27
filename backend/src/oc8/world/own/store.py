"""Writes what a member's own feeds say, for the member bound to their source."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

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

Kind = Literal["appointment", "mail"]
Role = Literal["from", "to", "with"]

#: What is kept, and shown: by the end of an appointment and the time of a mail.
KEPT_BACK: Final = dt.timedelta(days=90)
KEPT_AHEAD: Final = dt.timedelta(days=180)
#: Of one entry. A round letter has thousands.
MOST_PEOPLE: Final = 200
#: A cut address leads elsewhere, so a longer one is left out.
_URL_CHARS: Final = 2000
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
    #: Of an all-day appointment see `contract.days`.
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


def _in_days(change: OwnChange) -> OwnChange:
    """An all-day appointment by the days its times name where they were said."""
    if not change.all_day:
        return change
    midnight = dt.time(tzinfo=dt.UTC)
    first = change.starts_at.date()
    after = max((change.ends_at or change.starts_at).date(), first + dt.timedelta(days=1))
    return replace(
        change,
        starts_at=dt.datetime.combine(first, midnight),
        ends_at=dt.datetime.combine(after, midnight),
    )


def _is_in_window(change: OwnChange, now: dt.datetime) -> bool:
    ends = change.ends_at or change.starts_at
    return ends >= now - KEPT_BACK and change.starts_at <= now + KEPT_AHEAD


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
    another account, or somebody else's claim."""
    now = now or dt.datetime.now(dt.UTC)
    last = {change.there: _in_days(change) for change in changes}
    kept = [change for change in last.values() if _is_in_window(change, now)]
    if not await _hold(db, source):
        return False
    await remove(db, source, last.keys() - {change.there for change in kept})
    for start in range(0, len(kept), _AT_ONCE):
        await _write(db, source, kept[start : start + _AT_ONCE], reading)
    return True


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
    entry = m.WorldOwnEntry
    await bind_member(db, source.member_id)
    await db.execute(
        delete(entry)
        .where(entry.source_id == source.id, one_of(entry.there, [_clean(id_) for id_ in there]))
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


async def _write(
    db: AsyncSession, source: m.WorldOwnSource, changes: Sequence[OwnChange], reading: int
) -> None:
    entry, person = m.WorldOwnEntry, m.WorldOwnPerson
    whose = {"tenant_id": source.tenant_id, "member_id": source.member_id}
    whole = {"source_id": source.id, "reading": reading, **whose}
    rows = [{"id": uuid7(), **whole, **_columns(one)} for one in changes]
    if not rows:
        return
    new = pg_insert(entry).values(rows)
    what = ["reading", *(name for name in _columns(changes[0]) if name != "there")]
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
        {"id": uuid7(), "entry_id": ids[_clean(one.there)], **whose, **_person(who)}
        for one in changes
        for who in one.people[:MOST_PEOPLE]
    ]
    if people:
        await db.execute(insert(person), people)


def _columns(change: OwnChange) -> dict[str, Any]:
    url = _clean(change.url or "")
    ends = change.ends_at
    return {
        "there": _clean(change.there),
        "kind": change.kind,
        "title": _clean(change.title)[:NAME_CHARS],
        "starts_at": change.starts_at,
        "ends_at": ends if ends is not None and ends > change.starts_at else None,
        "all_day": change.all_day,
        "place": _clean(change.place or "")[:NAME_CHARS] or None,
        "outgoing": change.outgoing,
        "thread": _clean(change.thread or "") or None,
        "url": url if 0 < len(url) <= _URL_CHARS else None,
        "cancelled": change.cancelled,
    }


def _person(who: Participant) -> dict[str, str | None]:
    # Also a placeholder like `noreply@`: no record has one as its key (`world.keys`).
    mail = normalised_address(who.mail or "")
    return {
        "mail": mail,
        "domain": normalise("domain", mail.partition("@")[2]) if mail is not None else None,
        "name": _clean(who.name or "")[:NAME_CHARS] or None,
        "role": who.role,
    }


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
    "remove",
    "remove_unread",
]
