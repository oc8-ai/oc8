"""Fills the map from the systems that are switched on, and keeps it current.

A pass reads some pages of every kind of record of a source, a few minutes after
the last one. Per kind, in this order (`WorldCursor.token` holds how far each is):

- `live`: what changed since the last pass, from the first pass on.
- `fill`: once, first the open records and the last 90 days, then the older ones.
- `open`: once a night all open records again. A system may compute a status anew
  without a new change time.
- `list`: once a night the ids and change times of all records. What has another
  time than the map, newer or older, is read again. Only a record that the whole
  list misses, and that is not there when asked for by its id, is removed.
- `sweep`: after a night in which every kind that may name such records was listed,
  those that are there only while another names them, and that none names.

No lock is held while a system is asked. A pass claims its cursors by the time in
`next_at`; a page and the token behind it are stored in one transaction that holds
the source and still finds the claim. Whatever changes the source from outside
clears it, and the pass ends without a trace of the page.

What a system says reaches no log line, no audit event and no problem.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.prompts import resolve_timezone
from oc8.db.session import tenant_session
from oc8.events.sources import backoff_seconds
from oc8.world.contract import Condition, EntityDecl, WorldDecl
from oc8.world.fetch import (
    Incomplete,
    LoginCheck,
    LoginRefused,
    Page,
    SourceUnavailable,
    fetch_page,
    lacks_optional,
    may_test,
)
from oc8.world.joins import rejoin, remove, sharing, working_at
from oc8.world.position import OutOfOrder, Position, second
from oc8.world.problems import Problem, WorldProblem
from oc8.world.sources import (
    SourceRefused,
    connection_of,
    follow,
    login_of,
    mapped,
    never_read,
    refused,
    source_connection,
    source_of,
    stop,
)
from oc8.world.touches import attach_history
from oc8.world.translate import Translated, Unreadable, as_id, changed_at, translate
from oc8.world.watch.run import nudge
from oc8.world.write import MOST_STEPS, Named, Written, compared, links_of, named, write

logger = logging.getLogger(__name__)

#: How often a source is read, and how soon after a long pass at the earliest: a
#: change stored late is looked back at for two minutes.
INTERVAL: Final = dt.timedelta(minutes=5)
REST: Final = dt.timedelta(minutes=2)
#: The most pages of one pass, over all kinds of record of the source.
PASS_PAGES: Final = 20
#: The most a pass takes. The claim outlasts it: after a crash it runs out.
PASS_TIMEOUT_S: Final = 600.0
CLAIM: Final = dt.timedelta(minutes=15)
#: Of the first fill, what is read before everything else.
RECENT: Final = dt.timedelta(days=90)
#: Local time at which a night's work is due.
NIGHT_HOUR: Final = 2
#: The most pages of ids that are counted together.
LIST_PAGES: Final = 10
#: How often a part of the list may not match its count before the night ends.
LIST_TRIES: Final = 5
#: A list that did not match for so many nights in a row is shown as a problem.
LIST_NIGHTS: Final = 3
#: Removed without asking: at most one in so many records, or this few.
GONE_SHARE: Final = 5
GONE_FEW: Final = 5
#: The most records that are looked at together for whether one names them.
SWEEP_ROWS: Final = 500
#: Passes in a row in which the login opened no kind at all.
CLOSED_PASSES: Final = 3
#: How often is looked for sources that are due, and how many are read at once.
TICK_S: Final = 30.0
SOURCES_AT_ONCE: Final = 6
#: A source with nightly work or a round of changes left is read again by the next
#: look. Such take no more than these of the places: other sources go on.
SOON: Final = dt.timedelta(seconds=TICK_S - 5)
LISTS_AT_ONCE: Final = 4

RUNNING: Final = ("filling", "live")
#: Somebody has to look at the login: to go on asking would be of no use.
_STOPS: Final = frozenset({"login_incomplete", "login_missing", "login_refused", "wrong_login"})
#: May hit one kind of record alone, and be over at the next try.
_PASSING: Final = frozenset({"busy", "no_answer", "unreachable"})


@dataclass
class PassResult:
    """What a pass did, in numbers."""

    pages: int = 0
    new: int = 0
    changed: int = 0
    removed: int = 0
    problem: Problem | None = None


class _Lost(Exception):
    """The source is not this pass's any more."""


class _Spent(Exception):
    """No page is left, or no time. The next pass goes on."""


@dataclass
class _Kind:
    entity: str
    decl: EntityDecl
    phase: str
    token: dict[str, Any]
    live_done: bool = False
    finished: bool = False
    #: Something was asked of it in this pass.
    tried: bool = False
    refused: bool = False
    problem: Problem | None = None
    #: Its list did not match: not at once again.
    unmatched: bool = False


async def sync_once(
    source_id: uuid.UUID, entity: str, *, tenant_id: uuid.UUID, now: dt.datetime
) -> PassResult:
    """A pass over one kind of record, if it is due and nobody else reads it."""
    return await _Pass(tenant_id, source_id, now, only=entity).run()


async def sync_source(
    source_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    now: dt.datetime,
    stopping: asyncio.Event | None = None,
) -> PassResult:
    """A pass over every kind of record that is due."""
    return await _Pass(tenant_id, source_id, now, stopping=stopping).run()


class _Pass:
    def __init__(
        self,
        tenant_id: uuid.UUID,
        source_id: uuid.UUID,
        now: dt.datetime,
        *,
        only: str | None = None,
        stopping: asyncio.Event | None = None,
    ) -> None:
        self.tenant_id, self.source_id, self.only = tenant_id, source_id, only
        self.began, self._ticks = now, time.monotonic()
        self.claim = now + CLAIM
        self.stopping = stopping
        self.left = PASS_PAGES
        self.check = LoginCheck()
        self.result = PassResult()
        self.kinds: list[_Kind] = []
        #: Kinds the login does not open.
        self.closed: set[str] = set()
        self.world: WorldDecl
        self.areas: Mapping[str, str]
        #: The source as this pass began with it. Never stored: what is learnt of
        #: the login on it goes to the stored one with the next write.
        self.asked: m.WorldSource
        #: The login's last change when it was used last.
        self.login_as_of: dt.datetime | None = None
        self.night = ""
        #: The kind that failed last: the next pass begins with the one after it.
        self.failed: str | None = None

    def now(self) -> dt.datetime:
        return self.began + dt.timedelta(seconds=time.monotonic() - self._ticks)

    async def run(self) -> PassResult:
        try:
            if not await self._begin():
                return self.result
            await self._work()
            await self._end()
        except _Lost:
            pass
        return self.result

    # ------------------------------------------------------------ begin and end

    async def _begin(self) -> bool:
        async with tenant_session(self.tenant_id) as db:
            try:
                conn = await source_connection(db, self.tenant_id, self.source_id)
                if mapped(conn) is None:
                    # Not `follow`: it would empty the map, and a capa that is not
                    # on this machine's disk now may be so in a minute.
                    return await self._without_map(db)
                await follow(db, conn)
                source = await source_of(db, self.tenant_id, self.source_id)
                # Read again: until now it could still change.
                found = mapped(await connection_of(db, self.tenant_id, source.connection_id))
            except SourceRefused:
                return False
            if source.state not in RUNNING or found is None:
                return False
            declared, self.world = found
            self.areas = declared.data_areas
            cursors = await self._claimed(db, source)
            zone = await db.scalar(
                select(m.Organization.timezone).where(m.Organization.id == self.tenant_id)
            )
            local = self.began.astimezone(resolve_timezone(zone or "")[1])
            self.night = (local - dt.timedelta(hours=NIGHT_HOUR)).date().isoformat()
            self.asked = m.WorldSource(
                tenant_id=source.tenant_id,
                connection_id=source.connection_id,
                system_key=source.system_key,
                target=source.target,
                credential_id=source.credential_id,
                oauth_connection_id=source.oauth_connection_id,
                without_optional=dict(source.without_optional),
            )
            self.kinds = [
                _Kind(c.entity, self.world.entities[c.entity], c.phase, dict(c.token or {}))
                for c in cursors
            ]
        return bool(self.kinds)

    async def _without_map(self, db: AsyncSession) -> bool:
        source = await source_of(db, self.tenant_id, self.source_id)
        if source.state in RUNNING:
            source.problem = self.result.problem = "no_map"
            for cursor in await self._cursors(db):
                _put_off(cursor, self.began)
        return False

    async def _claimed(self, db: AsyncSession, source: m.WorldSource) -> list[m.WorldCursor]:
        entities = list(self.world.entities)
        # One the capa no longer declares is not read any more.
        await db.execute(
            delete(m.WorldCursor).where(
                m.WorldCursor.source_id == source.id, m.WorldCursor.entity.not_in(entities)
            )
        )
        await db.execute(
            insert(m.WorldCursor)
            .values(
                [
                    {
                        "id": uuid.uuid4(),
                        "tenant_id": source.tenant_id,
                        "source_id": source.id,
                        "entity": entity,
                    }
                    for entity in entities
                ]
            )
            .on_conflict_do_nothing()
        )
        cursor = m.WorldCursor
        due = or_(cursor.next_at.is_(None), cursor.next_at <= self.began)
        rows = await db.scalars(
            select(cursor)
            .where(cursor.source_id == source.id, due)
            .order_by(cursor.next_at.nulls_first())
            .with_for_update(skip_locked=True)
        )
        found = [row for row in rows if self.only in (None, row.entity)]
        for row in found:
            row.next_at = self.claim
        cursors = await self._cursors(db)
        self.closed = {row.entity for row in cursors if refused(row)}
        first = next((entities.index(c.entity) + 1 for c in cursors if _part(c, "failed")), 0)
        order = entities[first:] + entities[:first]
        return sorted(found, key=lambda row: order.index(row.entity))

    async def _cursors(self, db: AsyncSession) -> list[m.WorldCursor]:
        await db.flush()
        rows = await db.scalars(
            select(m.WorldCursor)
            .where(m.WorldCursor.source_id == self.source_id)
            .order_by(m.WorldCursor.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return list(rows)

    async def _held(self, db: AsyncSession) -> m.WorldSource:
        """The source, locked, if it is still the one this pass reads."""
        try:
            source = await source_of(db, self.tenant_id, self.source_id)
        except SourceRefused:
            raise _Lost from None
        same = ("system_key", "target", "credential_id", "oauth_connection_id")
        if source.state not in RUNNING or any(
            getattr(source, name) != getattr(self.asked, name) for name in same
        ):
            raise _Lost
        return source

    async def _end(self) -> None:
        async with tenant_session(self.tenant_id) as db:
            source = await self._held(db)
            cursors = {cursor.entity: cursor for cursor in await self._cursors(db)}
            mine = [k for k in self.kinds if self._is_mine(cursors.get(k.entity))]
            if not mine:
                raise _Lost
            if len(mine) == len(self.kinds):
                source.without_optional = dict(self.asked.without_optional)
            problem = self.result.problem
            if problem in _STOPS:
                login = await login_of(db, source)
                if login is None or login.updated_at == self.login_as_of:
                    await self._stop(db, source, problem)
                    for kind in mine:
                        cursors[kind.entity].next_at = None
                    return
                # Somebody corrected it meanwhile: it is asked again at once.
                self.result.problem = None
                for kind in mine:
                    cursors[kind.entity].next_at = None
                return
            now = self.now()
            soon = problem is None and any(self._is_left(kind) for kind in mine)
            for kind in mine:
                self._release(
                    kind, cursors[kind.entity], now, everything=problem is not None, soon=soon
                )
            for entity, cursor in cursors.items():
                if self.failed is not None or cursor in [cursors[k.entity] for k in mine]:
                    _mark(cursor, "failed", entity == self.failed)
            self.result.problem = problem or next((k.problem for k in mine if k.problem), None)
            if self.result.problem is None and any(
                (_part(cursor, "unlisted") or 0) >= LIST_NIGHTS for cursor in cursors.values()
            ):
                self.result.problem = "incomplete"
            waiting = any(c.failures and not refused(c) for c in cursors.values())
            if self.result.problem is not None or not waiting:
                source.problem = self.result.problem
            await self._arrived(db, source, list(cursors.values()))

    def _is_mine(self, cursor: m.WorldCursor | None) -> bool:
        return cursor is not None and cursor.next_at == self.claim

    def _release(
        self,
        kind: _Kind,
        cursor: m.WorldCursor,
        now: dt.datetime,
        *,
        everything: bool,
        soon: bool,
    ) -> None:
        off = everything or kind.refused or kind.problem is not None
        if kind.refused:
            _mark(cursor, "refused", True)
        elif kind.tried and not off:
            _mark(cursor, "refused", False)
        _mark(cursor, "soon", soon and not off)
        if off:
            _put_off(cursor, now)
            return
        cursor.next_at = self.began + SOON if soon else max(self.began + INTERVAL, now + REST)
        if kind.tried:
            cursor.failures = 0
        # Filled once, and filled again for a field that came back: no older for it.
        if kind.live_done and (kind.phase == "live" or cursor.last_ok_at is not None):
            cursor.last_ok_at = dt.datetime.fromisoformat(kind.token["began"])

    def _is_left(self, kind: _Kind) -> bool:
        """What cannot wait for the next ordinary pass."""
        if kind.refused or kind.problem is not None or "live" not in kind.token:
            return False
        if not kind.live_done:
            # What changes meanwhile comes only with the round after it.
            return not Position.load(kind.token["live"]).settled
        if kind.phase != "live" or kind.unmatched:
            return False
        return self._open_is_due(kind) or self._list_is_due(kind)

    async def _arrived(
        self, db: AsyncSession, source: m.WorldSource, cursors: list[m.WorldCursor]
    ) -> None:
        """Whether there is nothing left to fill."""
        if all(refused(cursor) for cursor in cursors):
            if min(cursor.failures for cursor in cursors) >= CLOSED_PASSES:
                await self._stop(db, source, "kind_not_readable")
        elif source.state == "filling" and all(
            cursor.phase == "live" or refused(cursor) for cursor in cursors
        ):
            source.state = "live"

    async def _stop(self, db: AsyncSession, source: m.WorldSource, problem: Problem) -> None:
        from oc8.notifications.events import on_source_stopped

        self.result.problem = problem
        await stop(db, source, problem)
        await on_source_stopped(db, source)

    # --------------------------------------------------------------------- work

    async def _work(self) -> None:
        """A page of every kind in turn, so that a big one does not hold up the
        others."""
        worked, away = False, 0
        while any(not kind.finished for kind in self.kinds):
            for kind in self.kinds:
                if kind.finished:
                    continue
                try:
                    await self._step(kind)
                    worked = True
                except _Spent:
                    return
                except LoginRefused as exc:
                    if exc.code != "kind_not_readable":
                        self.result.problem = exc.code
                        return
                    # Its app is not installed, or it is not opened to the login.
                    kind.refused = kind.finished = True
                    self.closed.add(kind.entity)
                except SourceUnavailable as exc:
                    kind.problem, kind.finished = exc.code, True
                    self.failed = kind.entity
                    away += 1
                    # Two kinds and nothing that worked: it is the system.
                    if exc.code not in _PASSING or (away > 1 and not worked):
                        self.result.problem = exc.code
                        return
                except (Incomplete, OutOfOrder, Unreadable):
                    kind.problem, kind.finished = "incomplete", True
                    self.failed = kind.entity
                except (_Lost, WorldProblem):
                    raise
                except Exception as exc:
                    # Only its type: the text may quote a record.
                    logger.warning(
                        "map: %s of source %s failed: %s",
                        kind.entity,
                        self.source_id,
                        type(exc).__name__,
                    )
                    kind.problem, kind.finished = "incomplete", True
                    self.failed = kind.entity

    async def _step(self, kind: _Kind) -> None:
        if "live" not in kind.token:
            await self._start(kind)
        elif not kind.live_done:
            await self._live(kind)
        elif kind.phase != "live":
            await self._fill(kind)
        elif self._open_is_due(kind):
            await self._open(kind)
        elif self._list_is_due(kind):
            await self._list(kind)
        elif self._sweep_is_due(kind):
            await self._sweep(kind)
        else:
            kind.finished = True

    async def _ask(
        self,
        entity: str,
        where: Sequence[Any],
        order: str,
        *,
        limit: int | None = None,
        times_only: bool = False,
    ) -> Page:
        late = time.monotonic() - self._ticks >= PASS_TIMEOUT_S
        if self.left <= 0 or late or (self.stopping is not None and self.stopping.is_set()):
            raise _Spent
        self.left -= 1
        self.result.pages += 1
        problem: WorldProblem | None = None
        page: Page | None = None
        async with tenant_session(self.tenant_id) as db:
            login = await login_of(db, self.asked)
            if login is None:
                raise LoginRefused("login_missing")
            self.login_as_of = login.updated_at
            try:
                page = await fetch_page(
                    db,
                    self.asked,
                    entity,
                    login=login,
                    where=where,
                    order=order,
                    offset=0,
                    limit=limit or self.world.page.size,
                    check=self.check,
                    times_only=times_only,
                )
            except WorldProblem as exc:
                # A sign-in that was renewed is stored all the same.
                problem = exc
        if problem is not None:
            raise problem
        assert page is not None
        return page

    @asynccontextmanager
    async def _writing(
        self, kind: _Kind
    ) -> AsyncIterator[tuple[AsyncSession, m.WorldSource, m.WorldCursor]]:
        async with tenant_session(self.tenant_id) as db:
            source = await self._held(db)
            cursor = await db.scalar(
                select(m.WorldCursor)
                .where(m.WorldCursor.source_id == source.id, m.WorldCursor.entity == kind.entity)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if cursor is None or not self._is_mine(cursor):
                raise _Lost
            source.without_optional = dict(self.asked.without_optional)
            yield db, source, cursor
            await db.flush()

    async def _keep(self, kind: _Kind, token: dict[str, Any], phase: str | None = None) -> None:
        async with self._writing(kind) as (_, _, cursor):
            cursor.token, cursor.phase = token, phase or kind.phase
        kind.token, kind.phase = token, phase or kind.phase

    async def _store(
        self,
        kind: _Kind,
        records: Sequence[dict[str, Any]],
        asked_at: dt.datetime,
        token: dict[str, Any],
        phase: str | None = None,
        *,
        count: int = 0,
    ) -> None:
        """The records and how far they bring the kind, together or not at all. `count`:
        how many more the fill has read."""
        phase = phase or kind.phase
        some = [(kind.entity, translate(kind.decl, record)) for record in records]
        if kind.decl.optional:
            lacks = lacks_optional(self.asked, kind.entity)
            if token.get("lacked") and not lacks:
                # The field is back, and what was read without it lacks it still.
                token, phase = {**token, "lacked": False, "fill": None}, "recent"
            elif lacks:
                token = {**token, "lacked": True}
        some += await self._linked(some)
        async with self._writing(kind) as (db, source, cursor):
            written = await write(
                db,
                source,
                some,
                entities=self.world.entities,
                areas=self.areas,
                filled_to=await self._filled_to(db),
                asked_at=asked_at,
                now=self.now(),
            )
            await self._written(db, source, written)
            if kind.phase != "live":
                cursor.done += count
                if phase == "live":
                    cursor.total = cursor.done
            cursor.token, cursor.phase = token, phase
        nudge(self.tenant_id)
        kind.token, kind.phase, kind.tried = token, phase, True
        self.result.new += len(written.new)
        self.result.changed += len(written.changed)

    async def _filled_to(self, db: AsyncSession) -> dict[str, dt.datetime | None]:
        """Of each kind: a page may bring in records of others."""
        cursor = m.WorldCursor
        rows = await db.execute(
            select(cursor.entity, cursor.token).where(cursor.source_id == self.source_id)
        )
        return {entity: _filled_to(token or {}) for entity, token in rows.tuples()}

    async def _written(self, db: AsyncSession, source: m.WorldSource, written: Written) -> None:
        """Every reference that arrived (`written.new`) or changed is known here,
        before the page is committed. What hangs on them is done here."""
        refs = {ref.id for ref in (*written.new, *written.changed)}
        came = len(refs)
        refs |= written.left | await sharing(db, source.tenant_id, written.lost)
        refs |= await working_at(db, {ref.id for ref in written.new} | written.renamed)
        await rejoin(db, refs, came=came)
        # Last: it holds the runs it tells of until the commit.
        await attach_history(db, written.delivered)

    # -------------------------------------------------------------------- links

    async def _linked(
        self, records: Sequence[tuple[str, Translated]]
    ) -> list[tuple[str, Translated]]:
        """The records these bring in: one they name that comes only when named,
        and the one that a named person or address belongs to."""
        here: dict[Named, Translated] = {(e, t.ref["record_id"]): t for e, t in records}
        within = {name: _targets(t, names_another=False) for name, t in here.items()}
        looked = {to for t in here.values() for to in _targets(t, names_another=True)}
        brought: list[tuple[str, Translated]] = []
        seen: set[Named] = set()
        async with tenant_session(self.tenant_id) as db:
            for name in await named(db, self.source_id, [n for n, to in within.items() if to]):
                looked |= within[name]
        for _ in range(MOST_STEPS):
            looked -= seen
            if not looked:
                break
            seen |= looked
            async with tenant_session(self.tenant_id) as db:
                stored = await links_of(db, self.source_id, looked)
            missing: dict[str, list[str]] = {}
            for entity, record_id in sorted(looked - stored.keys() - here.keys()):
                waits = self.world.entities[entity].only_when_linked is not None
                if waits and entity not in self.closed:
                    missing.setdefault(entity, []).append(record_id)
            for entity, ids in missing.items():
                try:
                    for some in _batches(ids, self.world.page.size):
                        for record in await self._by_id(entity, some):
                            t = translate(self.world.entities[entity], record)
                            here[entity, t.ref["record_id"]] = t
                            brought.append((entity, t))
                except LoginRefused as exc:
                    if exc.code != "kind_not_readable":
                        raise
                    # That kind is closed, not the one that names it.
                    self.closed.add(entity)
            further: set[Named] = set()
            for name in looked:
                if name in here:
                    further |= _targets(here[name], names_another=False)
                else:
                    further |= {
                        (link.entity, link.record_id)
                        for link in stored.get(name, ())
                        if not link.names_another
                    }
            looked = further
        return brought

    async def _by_id(
        self,
        entity: str,
        ids: Collection[str],
        *,
        and_: Sequence[Any] = (),
        times_only: bool = False,
    ) -> list[dict[str, Any]]:
        where = [["id", "in", [as_id(record_id) for record_id in ids]], *and_]
        page = await self._ask(entity, where, "id", times_only=times_only)
        if not {str(record["id"]) for record in page.records} <= set(ids):
            raise Incomplete("incomplete")
        if page.total > len(page.records):
            raise Incomplete("incomplete")
        return page.records

    # ------------------------------------------------------ changes and the fill

    async def _newest(self, kind: _Kind) -> tuple[int | None, int]:
        """The newest change time there is, and how many records."""
        changed = kind.decl.changed
        page = await self._ask(
            kind.entity, [[changed, "!=", False]], f"{changed} desc,id desc", limit=1
        )
        kind.tried = True
        times = [_changed(kind.decl, record) for record in page.records]
        return (times[0] if times else None), page.total

    async def _start(self, kind: _Kind) -> None:
        began = second(self.now())
        newest, total = await self._newest(kind)
        now = second(self.now())
        limit = None if newest is None else min(newest, now)
        token: dict[str, Any] = {
            **kind.token,
            # What was made until then is no news. Stays when all is read again for a field.
            "filled_to": began if limit is None else limit,
            # What changes from here on, less the look back. An empty kind is read
            # from its first record on.
            "live": Position(limit).dump(),
            "open": {"night": self.night},
            "list": {"night": self.night},
        }
        phase = "live"
        if limit is not None:
            token |= self._new_fill(limit)
            phase = "recent"
        async with self._writing(kind) as (_, _, cursor):
            cursor.token, cursor.phase = token, phase
            cursor.done, cursor.total = 0, total
        kind.token, kind.phase = token, phase

    def _new_fill(self, limit: int) -> dict[str, Any]:
        """Up to `limit`: what is later, `live` reads."""
        return {
            "limit": limit,
            "cut": second(self.began - RECENT),
            "fill": Position(limit=limit).dump(),
        }

    async def _live(self, kind: _Kind) -> None:
        position = Position.load(kind.token["live"])
        token = dict(kind.token)
        if position.long:
            newest, _ = await self._newest(kind)
            now = second(self.now())
            position = position.limited(now if newest is None else newest, now)
            await self._keep(kind, {**token, "live": position.dump()})
            return
        asked_at = self.now()
        if position.settled:
            token["began"] = asked_at.isoformat()
        page, position = await self._stream(kind, position, [])
        token["live"] = position.dump()
        if position.long:
            await self._keep(kind, token)
            return
        await self._store(kind, page.records, asked_at, token)
        kind.live_done = position.settled

    async def _fill(self, kind: _Kind) -> None:
        token = dict(kind.token)
        if not token.get("fill"):
            newest, total = await self._newest(kind)
            now = second(self.now())
            token |= self._new_fill(min(newest or now, now))
            async with self._writing(kind) as (_, _, cursor):
                cursor.token, cursor.done, cursor.total = token, 0, total
            kind.token = token
            return
        asked_at = self.now()
        cut = [kind.decl.changed, "<", self._written_time(token["cut"])]
        if kind.phase == "older":
            only: list[Any] = [cut]
        else:
            only = [[kind.decl.changed, ">=", cut[2]]]
            opened = kind.decl.open_when
            if opened and may_test(self.asked, kind.entity, kind.decl, opened):
                only = ["|", *only, *_all_of(opened)]
        before = Position.load(token["fill"])
        page, position = await self._stream(kind, before, only)
        read = [(str(r["id"]), _changed(kind.decl, r)) for r in page.records]
        count = _read_anew(read, before, position, token["cut"], older=kind.phase == "older")
        phase = kind.phase
        if position.settled:
            phase = "older" if phase == "recent" else "live"
            position = Position(limit=token["limit"])
        token["fill"] = position.dump() if phase != "live" else None
        await self._store(kind, page.records, asked_at, token, phase, count=count)

    async def _stream(
        self, kind: _Kind, position: Position, only: Sequence[Any]
    ) -> tuple[Page, Position]:
        page_decl = self.world.page
        where = [*position.where(kind.decl.changed, page_decl.time_format), *only]
        page = await self._ask(kind.entity, where, position.order(kind.decl.changed))
        kind.tried = True
        times = [(str(record["id"]), _changed(kind.decl, record)) for record in page.records]
        after = position.after(times, total=page.total, size=page_decl.size, now=second(self.now()))
        return page, after

    def _written_time(self, at: int) -> str:
        return dt.datetime.fromtimestamp(at, dt.UTC).strftime(self.world.page.time_format)

    # --------------------------------------------------------- the night: status

    def _open_is_due(self, kind: _Kind) -> bool:
        state = kind.token["open"]
        return bool(state.get("busy")) or state["night"] != self.night

    async def _open(self, kind: _Kind) -> None:
        """First what is open there, then what is open here and was not among it."""
        state = dict(kind.token["open"])
        opened = kind.decl.open_when
        if opened is None:
            await self._keep(kind, {**kind.token, "open": {"night": self.night}})
            return
        if not state.get("busy"):
            state = {"night": state["night"], "busy": self.now().isoformat(), "last": None}
        asked_at = self.now()
        if "ref" not in state:
            if not may_test(self.asked, kind.entity, kind.decl, opened):
                await self._keep(kind, {**kind.token, "open": {**state, "ref": None}})
                return
            where = [*map(list, opened), *_beyond(state["last"])]
            page = await self._ask(kind.entity, where, "id")
            ids = _ascending(page, state["last"])
            if page.total <= len(ids):
                state["ref"] = None
            else:
                state["last"] = ids[-1]
            await self._store(kind, page.records, asked_at, {**kind.token, "open": state})
            return
        ref = m.WorldRef
        async with tenant_session(self.tenant_id) as db:
            rows = (
                await db.execute(
                    select(ref.id, ref.record_id)
                    .where(
                        ref.source_id == self.source_id,
                        ref.entity == kind.entity,
                        ref.is_open.is_(True),
                        ref.seen_at < dt.datetime.fromisoformat(state["busy"]),
                        *([ref.id > uuid.UUID(state["ref"])] if state["ref"] else []),
                    )
                    .order_by(ref.id)
                    .limit(self.world.page.size)
                )
            ).all()
        if not rows:
            await self._keep(kind, {**kind.token, "open": {"night": self.night}})
            return
        records = await self._by_id(kind.entity, [record_id for _, record_id in rows])
        state["ref"] = str(rows[-1][0])
        # One that does not come is for the list to judge.
        await self._store(kind, records, asked_at, {**kind.token, "open": state})

    # --------------------------------------------------- the night: what was missed or is gone

    def _list_is_due(self, kind: _Kind) -> bool:
        state = kind.token.get("list")
        return state is None or bool(state.get("busy")) or state["night"] != self.night

    async def _list(self, kind: _Kind) -> None:
        state = dict(kind.token.get("list") or {})
        if not state.get("busy"):
            state = {"busy": True, "lo": None, "missing": [], "tries": 0}
        if state.get("again"):
            await self._again(kind, state)
        elif state.get("new"):
            await self._new(kind, state)
        elif state.get("remove"):
            await self._remove(kind, state)
        elif state.get("remove") is not None:
            await self._keep(kind, {**kind.token, "list": {"night": self.night, "whole": True}})
        else:
            await self._list_part(kind, state)

    async def _list_part(self, kind: _Kind, state: dict[str, Any]) -> None:
        """A range of ids that was listed whole: every page follows the last id,
        and there are as many as the system counts in it. Counted range by range,
        as in the hours a long list takes some records always come and go."""
        lo, listed = state["lo"], dict[int, dt.datetime | None]()
        read, last, whole = 0, lo, False
        if self.left < 2:
            raise _Spent
        for _ in range(min(LIST_PAGES, self.left - 1)):
            page = await self._ask(kind.entity, _beyond(last), "id", times_only=True)
            ids = _ascending(page, last)
            times = (changed_at(kind.decl, record) for record in page.records)
            listed |= dict(zip(ids, times, strict=True))
            read, last = read + len(ids), ids[-1] if ids else last
            whole = page.total <= len(ids)
            if whole:
                break
        until = [] if whole else [["id", "<=", last]]
        count = await self._ask(kind.entity, [*_beyond(lo), *until], "id", limit=1, times_only=True)
        if count.total != len(listed) or read != len(listed):
            await self._not_matched(kind, state)
            return
        async with self._writing(kind) as (db, source, cursor):
            found = await compared(
                db, source.id, kind.entity, listed, beyond=lo, until=None if whole else last
            )
            again, new = found.differing + found.unknown, list[int]()
            if kind.decl.only_when_linked is not None:
                asked = [(kind.entity, str(id_)) for id_ in found.unknown]
                come = {int(id_) for _, id_ in await named(db, source.id, asked)}
                new = [id_ for id_ in found.unknown if id_ not in come]
                again = [*found.differing, *sorted(come)]
            missing = [*state["missing"], *found.missing]
            state |= {"missing": missing, "again": again, "new": new, "lo": last, "tries": 0}
            token = dict(kind.token)
            if whole:
                cursor.listed_at = self.now()
                token.pop("unlisted", None)
                gone = self._judge(token, missing, await self._stored(db, kind))
                if gone is None:
                    token |= {"gone": {"ids": missing}, "list": {"night": self.night}}
                    cursor.token = token
                    await self._stop(db, source, "many_gone")
                    # Whoever answers, it is read at once.
                    cursor.next_at = None
                else:
                    state["remove"] = gone
            if self.result.problem != "many_gone":
                token["list"] = state
                cursor.token = token
        if self.result.problem == "many_gone":
            raise _Lost
        kind.token, kind.tried = token, True

    async def _not_matched(self, kind: _Kind, state: dict[str, Any]) -> None:
        token = {**kind.token, "list": {**state, "tries": state["tries"] + 1}}
        if token["list"]["tries"] >= LIST_TRIES:
            # What an administrator answered waits for the next night.
            token |= {
                "list": {"night": self.night},
                "unlisted": token.get("unlisted", 0) + 1,
            }
        await self._keep(kind, token)
        kind.finished = kind.unmatched = True

    async def _stored(self, db: AsyncSession, kind: _Kind) -> int:
        ref = m.WorldRef
        return (
            await db.scalar(
                select(func.count()).where(
                    ref.source_id == self.source_id, ref.entity == kind.entity
                )
            )
            or 0
        )

    def _judge(self, token: dict[str, Any], missing: list[int], stored: int) -> list[int] | None:
        """Which of the missing records go. None: too many to go unasked."""
        gone, keep = token.pop("gone", None), token.pop("keep", False)
        if keep:
            return []
        if gone is not None and gone.get("sure"):
            return sorted(set(missing) & set(gone["ids"]))
        many = len(missing) > GONE_FEW and len(missing) * GONE_SHARE > stored
        return None if many else missing

    async def _again(self, kind: _Kind, state: dict[str, Any]) -> None:
        """Changed without the changes showing it, or not in the map though it
        belongs there."""
        ids, state["again"] = _split(state["again"], self.world.page.size)
        asked_at = self.now()
        records = await self._by_id(kind.entity, [str(id_) for id_ in ids])
        await self._store(kind, records, asked_at, {**kind.token, "list": state})

    async def _new(self, kind: _Kind, state: dict[str, Any]) -> None:
        """Not in the map, and no record there names it: those that do not wait
        for one. Asked for together, as most nights there are none."""
        waits = kind.decl.only_when_linked
        assert waits is not None
        asked_at = self.now()
        where = [["id", "in", state["new"]], "!", *_all_of(waits)]
        page = await self._ask(kind.entity, where, "id")
        ids = _ascending(page, None)
        if not set(ids) <= set(state["new"]):
            raise Incomplete("incomplete")
        left = page.total > len(ids)
        state["new"] = [id_ for id_ in state["new"] if left and id_ > ids[-1]]
        await self._store(kind, page.records, asked_at, {**kind.token, "list": state})

    async def _remove(self, kind: _Kind, state: dict[str, Any]) -> None:
        some, state["remove"] = _split(state["remove"], self.world.page.size)
        ids = [str(id_) for id_ in some]
        there = {str(r["id"]) for r in await self._by_id(kind.entity, ids, times_only=True)}
        token = {**kind.token, "list": state}
        async with self._writing(kind) as (db, source, cursor):
            gone = await db.scalars(
                select(m.WorldRef.id).where(
                    m.WorldRef.source_id == source.id,
                    m.WorldRef.entity == kind.entity,
                    m.WorldRef.record_id.in_([id_ for id_ in ids if id_ not in there]),
                )
            )
            removed = await remove(db, source, gone.all())
            cursor.token = token
        kind.token = token
        self.result.removed += removed

    # ------------------------------------------------- the night: named no more

    def _sweep_is_due(self, kind: _Kind) -> bool:
        listed = kind.token.get("list") or {}
        waits = kind.decl.only_when_linked is not None
        return waits and listed.get("whole", False) and kind.token.get("swept") != self.night

    async def _sweep(self, kind: _Kind) -> None:
        """Removes what is there only while another record names it, and that none
        names. Only when nothing that may name it can be missing in the map."""
        ref = m.WorldRef
        async with self._writing(kind) as (db, source, cursor):
            cursors = {one.entity: one for one in await self._cursors(db)}
            if not all(self._is_listed(cursors.get(e)) for e in _naming(self.world, kind.entity)):
                kind.finished = True
                return
            beyond = kind.token.get("sweep")
            rows = (
                await db.execute(
                    select(ref.id, ref.record_id)
                    .where(
                        ref.source_id == source.id,
                        ref.entity == kind.entity,
                        ref.only_when_named,
                        *([ref.id > uuid.UUID(beyond)] if beyond else []),
                    )
                    .order_by(ref.id)
                    .limit(SWEEP_ROWS)
                )
            ).all()
            kept = await named(db, source.id, [(kind.entity, id_) for _, id_ in rows])
            gone = [ref_id for ref_id, id_ in rows if (kind.entity, id_) not in kept]
            if gone:
                await remove(db, source, gone)
            token = {**kind.token, "sweep": str(rows[-1][0]) if rows else None}
            if len(rows) < SWEEP_ROWS:
                del token["sweep"]
                token["swept"] = self.night
            cursor.token = token
        kind.token = token
        self.result.removed += len(gone)

    def _is_listed(self, cursor: m.WorldCursor | None) -> bool:
        """Listed whole this night, or never read: that names nothing."""
        if cursor is None:
            return False
        listed = _part(cursor, "list") or {}
        whole = listed.get("whole", False) and listed["night"] == self.night
        return never_read(cursor) or (whole and not refused(cursor))


# ----------------------------------------------------------------------- helpers


def _put_off(cursor: m.WorldCursor, now: dt.datetime) -> None:
    cursor.failures += 1
    cursor.next_at = now + dt.timedelta(seconds=backoff_seconds(cursor.failures))


def _part(cursor: m.WorldCursor, name: str) -> Any:
    return (cursor.token or {}).get(name)


def _mark(cursor: m.WorldCursor, name: str, on: bool) -> None:
    token = {key: value for key, value in (cursor.token or {}).items() if key != name}
    cursor.token = ({**token, name: True} if on else token) or None


def _filled_to(token: Mapping[str, Any]) -> dt.datetime | None:
    if "live" not in token:
        return None
    # One from before this was kept has the limit of its filling, or was empty then.
    at = token.get("filled_to", token.get("limit", 0))
    # The whole of that second.
    return dt.datetime.fromtimestamp(at + 1, dt.UTC) - dt.datetime.resolution


def _split(ids: list[int], size: int) -> tuple[list[int], list[int]]:
    return ids[:size], ids[size:]


def _naming(world: WorldDecl, entity: str) -> set[str]:
    """The kinds that may name a record of `entity`, also through what belongs to
    it, and itself."""
    found, followed, looked = {entity}, {entity}, [entity]
    while looked:
        to = looked.pop()
        for kind, decl in world.entities.items():
            links = [link for link in decl.links if link.entity == to]
            within = decl.part_of is not None and decl.part_of.entity == to
            within = within or any(not link.names_another for link in links)
            if links or within:
                found.add(kind)
            if within and kind not in followed:
                followed.add(kind)
                looked.append(kind)
    return found


def _targets(t: Translated, *, names_another: bool) -> set[Named]:
    return {(li.entity, li.record_id) for li in t.links if li.names_another == names_another}


def _batches(ids: list[str], size: int) -> Iterable[list[str]]:
    return (ids[start : start + size] for start in range(0, len(ids), size))


def _read_anew(
    page: Sequence[tuple[str, int]], before: Position, after: Position, cut: int, *, older: bool
) -> int:
    """How many records of a page of the fill count, each once in the whole of it: what is
    open and old comes with the recent ones and again with the older ones. Fewer than none
    where what was read of one second is about to be read again by its ids."""

    def of_this_part(at: int) -> bool:
        return older == (at < cut)

    if after.at is None:
        return 0
    if before.walk is not None:
        return sum(at == before.at and of_this_part(at) for _, at in page)
    # Beyond the position it is read again.
    count = sum(at <= after.at and of_this_part(at) for _, at in page)
    if after.walk is not None:
        count -= sum(at == after.at and of_this_part(at) for at in after.taken.values())
    return count


def _changed(decl: EntityDecl, record: dict[str, Any]) -> int:
    found = changed_at(decl, record)
    if found is None:
        raise OutOfOrder("no change time")
    return second(found)


def _all_of(condition: Condition) -> list[Any]:
    """A condition as one operand."""
    return ["&"] * (len(condition) - 1) + [list(test) for test in condition]


def _beyond(last: int | None) -> list[Any]:
    return [] if last is None else [["id", ">", last]]


def _ascending(page: Page, last: int | None) -> list[int]:
    """The ids of a page read in their order. Ids that are no numbers have an
    order only the system knows: nothing is concluded from those."""
    ids = [record["id"] for record in page.records]
    if any(not isinstance(id_, int) for id_ in ids) or ids != sorted(ids):
        raise OutOfOrder("not by id")
    if ids and last is not None and ids[0] <= last:
        raise OutOfOrder("not by id")
    return ids


# --------------------------------------------------------------------- the runner


async def due_sources(tenant_id: uuid.UUID, now: dt.datetime) -> list[tuple[uuid.UUID, bool]]:
    """Each with whether only what was left over brings it round before its time.
    One that has waited since counts like any other."""
    cursor, source = m.WorldCursor, m.WorldSource
    of_it = cursor.source_id == source.id
    due = or_(cursor.next_at.is_(None), cursor.next_at <= now)
    in_time = or_(
        cursor.next_at.is_(None),
        cursor.next_at <= now - INTERVAL,
        func.coalesce(cursor.token["soon"].as_boolean(), False).is_(False),
    )
    new = ~exists().where(of_it)
    async with tenant_session(tenant_id) as db:
        rows = await db.execute(
            select(source.id, ~or_(new, exists().where(of_it, due, in_time)))
            .where(
                source.tenant_id == tenant_id,
                source.state.in_(RUNNING),
                or_(new, exists().where(of_it, due)),
            )
            .order_by(func.random())
        )
        return [(source_id, soon) for source_id, soon in rows.tuples()]


type _Places = dict[uuid.UUID, asyncio.Task[None]]


async def run_world_sync(stop: asyncio.Event) -> None:
    """Read the sources that are due until `stop` is set, each in a task of its
    own: a slow system holds up no other. What is being read then ends with its
    page."""
    running: _Places = {}
    listing: _Places = {}
    while not stop.is_set():
        try:
            await _start_due(running, listing, stop)
        except Exception as exc:
            logger.error("map: looking for due sources failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=TICK_S)
        except TimeoutError:
            continue
    if left := [*running.values(), *listing.values()]:
        await asyncio.gather(*left, return_exceptions=True)


async def _start_due(running: _Places, listing: _Places, stop: asyncio.Event) -> None:
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    tenants = await list_runnable_tenant_ids()
    # Of more than fit, not always the same ones wait.
    random.shuffle(tenants)
    for tenant_id in tenants:
        if len(running) + len(listing) >= SOURCES_AT_ONCE or stop.is_set():
            return
        try:
            due = await due_sources(tenant_id, dt.datetime.now(dt.UTC))
        except Exception as exc:
            logger.warning("map: no sources for tenant %s: %s", tenant_id, type(exc).__name__)
            continue
        for source_id, soon in due:
            if source_id in running or source_id in listing:
                continue
            if len(running) + len(listing) >= SOURCES_AT_ONCE:
                return
            if soon and len(listing) >= LISTS_AT_ONCE:
                continue
            places = listing if soon else running
            task = asyncio.create_task(_guarded(tenant_id, source_id, stop))
            places[source_id] = task
            task.add_done_callback(_forget(places, source_id))


def _forget(places: _Places, source_id: uuid.UUID) -> Callable[[asyncio.Task[None]], None]:
    def forget(_: asyncio.Task[None]) -> None:
        places.pop(source_id, None)

    return forget


async def _guarded(tenant_id: uuid.UUID, source_id: uuid.UUID, stop: asyncio.Event) -> None:
    try:
        now = dt.datetime.now(dt.UTC)
        done = await sync_source(source_id, tenant_id=tenant_id, now=now, stopping=stop)
    except Exception as exc:
        # The claim keeps it from being tried at once.
        logger.warning("map: source %s failed: %s", source_id, type(exc).__name__)
        return
    logger.info(
        "map: source %s: %d page(s), %d new, %d changed, %d removed, problem %s",
        source_id,
        done.pages,
        done.new,
        done.changed,
        done.removed,
        done.problem,
    )


__all__ = ["PassResult", "due_sources", "run_world_sync", "sync_once", "sync_source"]
