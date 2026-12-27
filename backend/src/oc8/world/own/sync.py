"""Reads the feeds of members' own logins, each for its member alone.

Beside the map's runner and with places of its own, so that members' mailboxes never hold
up the organisation's systems. No transaction is open while a feed is read; the one that
renews a login's token is, so that no other renews it too. A pass
claims its source; a page and the token behind it are stored in one transaction that
still finds the claim (`store.put`). Whoever changes the source or its login clears the
claim, and the pass ends without a trace of the page.

`WorldOwnSource.token` holds where the feed goes on and which reading this is. A reading
as a whole (the first, each night's, one after `ResyncRequired`) marks each entry it
brings with its number. Only once it has ended are those without it removed: they are
gone, or the window has left them behind.

No subject, address or error text reaches a log line, a problem or a notice: of an error
only its class, as even the database quotes what it was given.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import random
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, fields
from typing import Any, Final

from sqlalchemy import or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.prompts import resolve_timezone
from oc8.db.session import bind_member, tenant_session
from oc8.events.sources import backoff_seconds
from oc8.oauth import tokens
from oc8.oauth.errors import OAuthError, OAuthReauthRequired
from oc8.world.own.contract import (
    Busy,
    LoginRefused,
    NoMailbox,
    OwnChange,
    OwnGone,
    OwnLogin,
    OwnProblem,
    OwnToken,
    RegisteredFeed,
    ResyncRequired,
    ScopeMissing,
    Window,
)
from oc8.world.own.gone import Login, login_edited
from oc8.world.own.sources import feeds_of, login_of, offer, opens
from oc8.world.own.store import account_of, put, remove, remove_unread

logger = logging.getLogger(__name__)

#: How many are read at once, whatever the map does meanwhile.
OWN_AT_ONCE: Final = 4
#: How often a feed is read, and what is added by chance so that they spread.
INTERVAL: Final = dt.timedelta(minutes=10)
SPREAD: Final = dt.timedelta(minutes=2)
#: The most of one pass. The claim outlasts it: after a crash it runs out.
PASS_PAGES: Final = 20
PASS_TIMEOUT_S: Final = 60.0
CLAIM: Final = dt.timedelta(minutes=5)
#: What a feed may say before it says where to go on from (`contract.OwnFeed`), counted
#: also where it repeats itself. One that says more has failed, and nothing of it is kept.
MOST_BETWEEN_TOKENS: Final = 5000
#: Characters of a token as JSON.
MOST_TOKEN: Final = 1_000_000
#: After so many items everything else in the process gets a turn: a feed that has them at
#: hand waits for nothing.
_TURN: Final = 200
#: How long a pass may take with all that belongs to it, and how long it is then waited
#: for. A feed that does not end by then is let go (`_guarded`).
LONGEST_PASS_S: Final = 120.0
GRACE_S: Final = 5.0
#: Local time from which, and within how many hours, all is read again.
NIGHT_HOUR: Final = 2
NIGHT_HOURS: Final = 4
#: How long a system may ask to be left alone.
LONGEST_PAUSE_S: Final = 6 * 3600
#: How long a source is tried again without getting any further.
STUCK_FOR: Final = dt.timedelta(hours=24)
#: How often is looked for what is due, and for logins that no feed was offered for.
TICK_S: Final = 30.0
OFFER_EVERY_S: Final = 3600.0
#: How long a feed may take to tidy up.
_CLOSE_S: Final = 5.0

RUNNING: Final = ("filling", "live")

#: The passes that did not end when they were told to, by source. They hold no place and
#: no claim, and are not begun again beside themselves.
_LET_GO: dict[uuid.UUID, asyncio.Task[PassResult]] = {}

#: Tenant, member and source.
type _Due = tuple[uuid.UUID, uuid.UUID, uuid.UUID]


@dataclass
class PassResult:
    """What a pass did, in numbers."""

    pages: int = 0
    #: The feed is up to date.
    finished: bool = False
    problem: OwnProblem | None = None


class _Lost(Exception):
    """The source is not this pass's any more."""


class _Stop(Exception):
    """The member has to look at the login."""

    def __init__(self, problem: OwnProblem) -> None:
        super().__init__(problem)
        self.problem = problem


class _Later(Exception):
    """Something that passes: it is tried again."""

    def __init__(self, problem: OwnProblem, wait_s: float = 0) -> None:
        super().__init__(problem)
        self.problem, self.wait_s = problem, wait_s


@dataclass(frozen=True)
class _Progress:
    """What `WorldOwnSource.token` holds."""

    #: The feed's own token.
    at: dict[str, Any] | None = field(default=None, repr=False)
    #: The number of the last reading as a whole, and whether it is still under way.
    reading: int = 0
    whole: bool = False
    #: The night whose reading this was.
    night: str = ""
    failures: int = 0
    #: When the first pass began that got no further, as ISO time. Not when the last good
    #: one was: nobody may have tried since.
    stuck_since: str | None = None

    @classmethod
    def of(cls, stored: dict[str, Any] | None) -> _Progress:
        """What a later version has added is left aside."""
        known = {one.name for one in fields(cls)}
        return cls(**{name: value for name, value in (stored or {}).items() if name in known})

    def further(self, **fields: Any) -> _Progress:
        """What went wrong before is over."""
        return self.with_(failures=0, stuck_since=None, **fields)

    def anew(self, night: str) -> _Progress:
        return self.with_(at=None, reading=self.reading + 1, whole=True, night=night)

    def with_(self, **fields: Any) -> _Progress:
        return _Progress(**{**self.__dict__, **fields})


def night_of(source_id: uuid.UUID, now: dt.datetime, zone: dt.tzinfo) -> str:
    """The last night that has begun for this source. They begin one after another."""
    begins = dt.timedelta(hours=NIGHT_HOUR, minutes=source_id.int % (NIGHT_HOURS * 60))
    return (now.astimezone(zone) - begins).date().isoformat()


async def sync_own(
    source_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    now: dt.datetime,
    stopping: asyncio.Event | None = None,
) -> PassResult:
    """A pass over one source, if it is due and nobody else reads it."""
    return await _Pass(tenant_id, member_id, source_id, now, stopping).run()


class _Pass:
    def __init__(
        self,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        source_id: uuid.UUID,
        now: dt.datetime,
        stopping: asyncio.Event | None,
    ) -> None:
        self.tenant_id, self.member_id, self.source_id = tenant_id, member_id, source_id
        self.began, self.stopping = now, stopping
        self.result = PassResult()
        self.is_claimed = False
        #: This pass began to read anew.
        self.is_anew = False
        #: As claimed.
        self.source: m.WorldOwnSource
        self.login: Login
        #: As stored.
        self.progress = _Progress()
        self.night = ""

    async def run(self) -> PassResult:
        try:
            if await self._claimed():
                await self._attempt()
        except _Lost:
            self.result.problem = None
        return self.result

    async def _attempt(self) -> None:
        try:
            await self._read(await self._feed(), await self._signed_in())
            await self._release()
        except _Lost:
            raise
        except _Stop as exc:
            await self._stopped(exc.problem)
        except _Later as exc:
            await self._put_off(exc.problem, exc.wait_s)
        except Exception as exc:
            logger.warning("own: source %s failed: %s", self.source_id, type(exc).__name__)
            await self._put_off("unreachable")

    # ------------------------------------------------------------ begin and end

    async def _claimed(self) -> bool:
        async with tenant_session(self.tenant_id) as db:
            row = m.WorldOwnSource
            await bind_member(db, self.member_id)
            source = await db.scalar(
                select(row)
                .where(row.id == self.source_id, *_due(self.began))
                .with_for_update(skip_locked=True)
            )
            if source is None:
                return False
            login = await login_of(db, source)
            if login is None:
                return False
            if account_of(login) != source.account:
                # Whoever changed it did not say so. The next look reads it anew.
                await login_edited(db, login)
                return False
            source.claimed_until = self.began + CLAIM
            await bind_member(db, self.member_id)
            await db.flush()
            zone = await db.scalar(
                select(m.Organization.timezone).where(m.Organization.id == self.tenant_id)
            )
            self.night = night_of(source.id, self.began, resolve_timezone(zone or "")[1])
            self.source, self.login = source, login
            self.progress = _Progress.of(source.token)
        self.is_claimed = True
        return True

    async def _release(self) -> None:
        next_at = self.began
        if self.result.finished:
            next_at += INTERVAL + random.random() * SPREAD
        fields: dict[str, Any] = {"next_at": next_at, "problem": None}
        if self.result.pages or self.result.finished:
            fields["read_at"] = dt.datetime.now(dt.UTC)
        await self._leave(**fields)

    async def give_up(self, *, late: bool) -> None:
        """From outside, whatever the pass is at. The claim goes with it, so that it
        stores nothing more."""
        if not self.is_claimed:
            return
        try:
            async with asyncio.timeout(GRACE_S):
                await (self._put_off("no_answer") if late else self._leave())
        except _Lost:
            return

    async def _put_off(self, problem: OwnProblem, wait_s: float = 0) -> None:
        if problem == "not_enabled":
            # An administrator's choice and no outage: the time to pause does not run.
            self.result.problem = problem
            token = self.progress.further().__dict__
            await self._leave(next_at=self.began + INTERVAL, problem=problem, token=token)
            return
        since = self.progress.stuck_since or self.began.isoformat()
        if self.began - dt.datetime.fromisoformat(since) >= STUCK_FOR:
            await self._stopped(problem)
            return
        progress = self.progress.with_(failures=self.progress.failures + 1, stuck_since=since)
        wait_s = max(backoff_seconds(progress.failures), min(wait_s, LONGEST_PAUSE_S))
        self.result.problem = problem
        await self._leave(
            next_at=self.began + dt.timedelta(seconds=wait_s),
            problem=problem,
            token=progress.__dict__,
        )

    async def _stopped(self, problem: OwnProblem) -> None:
        from oc8.notifications.events import on_own_source_stopped

        async with tenant_session(self.tenant_id) as db:
            await self._held(db)
            await self._set(
                db,
                state="paused",
                problem=problem,
                next_at=None,
                claimed_until=None,
                # Who switches it on again has all the time again.
                token=self.progress.further().__dict__,
            )
            await on_own_source_stopped(
                db, tenant_id=self.tenant_id, member_id=self.member_id, source_id=self.source_id
            )
        self.result.problem = problem

    async def _leave(self, **fields: Any) -> None:
        async with tenant_session(self.tenant_id) as db:
            await self._held(db)
            await self._set(db, claimed_until=None, **fields)

    async def _held(self, db: AsyncSession) -> None:
        if not await put(db, self.source, []):
            raise _Lost

    async def _set(self, db: AsyncSession, **fields: Any) -> None:
        """Of the source, which this transaction holds."""
        await bind_member(db, self.member_id)
        await db.execute(
            update(m.WorldOwnSource)
            .where(m.WorldOwnSource.id == self.source_id)
            .values(**fields)
            .execution_options(synchronize_session=False)
        )

    # ------------------------------------------------------------------- reading

    async def _feed(self) -> RegisteredFeed:
        async with tenant_session(self.tenant_id) as db:
            feed = (await feeds_of(db, self.login)).get(self.source.feed)
        if feed is None:
            raise _Later("not_enabled")
        if not opens(self.login, feed):
            raise _Stop("scope_missing")
        return feed

    async def _signed_in(self) -> OwnLogin:
        """In a transaction of its own, kept also when it is refused: a renewed token, or
        that there is none any more, holds for whoever uses the login next."""
        login, refused = self.login, False
        async with tenant_session(self.tenant_id) as db:
            if isinstance(login, m.Credential):
                fields = await _values(db, login)
                return OwnLogin(
                    self.source.account, credential_type=login.credential_type, fields=fields
                )
            if login.status != "active":
                raise _Stop("login_refused")
            token = ""
            try:
                token = await tokens.get_access_token(
                    db, tenant_id=self.tenant_id, connection_id=login.id
                )
            except OAuthReauthRequired:
                refused = True
            except OAuthError as exc:
                logger.warning("own: no token for %s: %s", self.source_id, type(exc).__name__)
        if refused:
            raise _Stop("login_refused")
        if not token:
            raise _Later("unreachable")
        return OwnLogin(
            self.source.account, provider=login.provider, fields={"access_token": token}
        )

    async def _read(self, registered: RegisteredFeed, login: OwnLogin) -> None:
        deadline = asyncio.get_running_loop().time() + PASS_TIMEOUT_S
        if self.progress.at is None or self.progress.night != self.night:
            # One that is under way goes on, also into the next night.
            if not (self.progress.whole and self.progress.at is not None):
                self._begin_anew()
        while True:
            began_with = self.progress.at
            try:
                self.result.finished = await self._follow(registered, login, deadline)
                return
            except ResyncRequired:
                if began_with is None:
                    # It had no token to refuse.
                    raise _Later("no_answer") from None
                self._begin_anew()

    def _begin_anew(self) -> None:
        self.progress = self.progress.anew(self.night)
        self.is_anew = True

    async def _follow(self, registered: RegisteredFeed, login: OwnLogin, deadline: float) -> bool:
        """Read and store page after page. Whether it is up to date."""
        clock = asyncio.get_running_loop().time
        waiting: dict[str, OwnChange | None] = {}
        said = 0
        stream = registered.feed.changes(login, self.progress.at, Window.at(self.began))
        try:
            while True:
                if self.stopping is not None and self.stopping.is_set():
                    return False
                try:
                    # Also here: who waits for nothing is never interrupted.
                    if clock() >= deadline:
                        raise TimeoutError
                    item = await _next(stream, deadline)
                except TimeoutError:
                    if clock() >= deadline and self.result.pages:
                        # What came until now is stored, and the next pass goes on.
                        return False
                    raise _Later("no_answer") from None
                if item is None:
                    await self._store(waiting, self.progress.further(whole=False), ended=True)
                    return True
                if isinstance(item, OwnToken):
                    if len(json.dumps(item.value)) > MOST_TOKEN:
                        raise ValueError("a token of any length")
                    # The same token again leads nowhere new. Without news a feed is up
                    # to date only once it has ended.
                    is_step = item.is_progress and not _same(item.value, self.progress.at)
                    # The first pages of one more new reading are no progress yet.
                    is_further = is_step and not self.is_anew
                    got = self.progress.further if is_further else self.progress.with_
                    await self._store(waiting, got(at=item.value))
                    waiting, said = {}, 0
                    if not is_step:
                        continue
                    self.result.pages += 1
                    if self.result.pages >= PASS_PAGES:
                        return False
                    continue
                if not isinstance(item, OwnChange | OwnGone):
                    raise TypeError("not of the contract")
                said += 1
                if said > MOST_BETWEEN_TOKENS:
                    raise OverflowError("no token")
                if said % _TURN == 0:
                    await asyncio.sleep(0)
                # The last one said counts.
                waiting[item.there] = item if isinstance(item, OwnChange) else None
        finally:
            await _closed(stream)

    async def _store(
        self, waiting: dict[str, OwnChange | None], progress: _Progress, *, ended: bool = False
    ) -> None:
        """These and where to go on from, or neither."""
        changes = [one for one in waiting.values() if one is not None]
        async with tenant_session(self.tenant_id) as db:
            reading = progress.reading
            if not await put(db, self.source, changes, now=self.began, reading=reading):
                raise _Lost
            await remove(db, self.source, [there for there, one in waiting.items() if one is None])
            if ended:
                if self.progress.whole:
                    await remove_unread(db, self.source, reading)
                await self._set(db, state="live")
            await self._set(db, token=progress.__dict__)
        self.progress = progress


def _same(token: dict[str, Any], stored: dict[str, Any] | None) -> bool:
    """As JSON, which is how it was stored."""
    return json.dumps(token, sort_keys=True) == json.dumps(stored, sort_keys=True)


async def _next(
    stream: AsyncIterator[OwnChange | OwnGone | OwnToken], deadline: float
) -> OwnChange | OwnGone | OwnToken | None:
    """None: the feed has ended. What an error says stays behind: it may quote an entry."""
    try:
        async with asyncio.timeout_at(deadline):
            return await anext(stream, None)
    except LoginRefused:
        raise _Stop("login_refused") from None
    except ScopeMissing:
        raise _Stop("scope_missing") from None
    except NoMailbox:
        raise _Stop("no_mailbox") from None
    except Busy as exc:
        wait_s = exc.retry_after_s
        raise _Later("busy", wait_s if isinstance(wait_s, int | float) else 0) from None


async def _closed(stream: Any) -> None:
    """A feed that was left has connections to give back."""
    close = getattr(stream, "aclose", None)
    if close is None:
        return
    try:
        async with asyncio.timeout(_CLOSE_S):
            await close()
    except Exception as exc:
        logger.warning("own: a feed did not end: %s", type(exc).__name__)


async def _values(db: AsyncSession, login: m.Credential) -> dict[str, str]:
    from oc8.credentials.service import CredentialFieldNotSet, resolve_credential_field
    from oc8.secrets.service import SecretNotFound

    fields: dict[str, str] = {}
    for key in {**(login.field_values or {}), **(login.secret_refs or {})}:
        try:
            fields[key] = await resolve_credential_field(
                db, tenant_id=login.tenant_id, credential_id=login.id, field_key=key
            )
        except CredentialFieldNotSet:
            continue
        except SecretNotFound:
            raise _Stop("login_incomplete") from None
    return fields


# ------------------------------------------------------------------------ the runner


def _due(now: dt.datetime) -> list[Any]:
    row = m.WorldOwnSource
    return [
        row.state.in_(RUNNING),
        or_(row.next_at.is_(None), row.next_at <= now),
        or_(row.claimed_until.is_(None), row.claimed_until <= now),
    ]


async def due_sources(tenant_id: uuid.UUID, now: dt.datetime) -> list[_Due]:
    """Of members who are still there. Nobody sees all members' sources at once, so each
    is asked for alone."""
    of_oauth, of_credential = m.OAuthConnection.owner_member_id, m.Credential.owner_member_id
    owners = union(
        select(of_oauth).where(m.OAuthConnection.tenant_id == tenant_id),
        select(of_credential).where(m.Credential.tenant_id == tenant_id),
    )
    found: list[_Due] = []
    async with tenant_session(tenant_id) as db:
        members = await db.scalars(
            select(m.OrgMember.id).where(
                m.OrgMember.tenant_id == tenant_id,
                m.OrgMember.deleted_at.is_(None),
                m.OrgMember.id.in_(owners),
            )
        )
        for member_id in members.all():
            await bind_member(db, member_id)
            ids = await db.scalars(select(m.WorldOwnSource.id).where(*_due(now)))
            found += [(tenant_id, member_id, source_id) for source_id in ids]
    return found


async def run_own_sync(stop: asyncio.Event) -> None:
    """Read what is due until `stop` is set. All that is due gets its turn before anything
    is looked for again, so a mailbox that takes many passes holds up nobody."""
    running: set[asyncio.Task[None]] = set()
    offered: dict[uuid.UUID, float] = {}
    while not stop.is_set():
        try:
            due = await _look(offered)
        except Exception as exc:
            logger.error("own: looking for due sources failed: %s", type(exc).__name__)
            due = []
        for one in due:
            if one[2] in _LET_GO:
                continue
            while len(running) >= OWN_AT_ONCE:
                _, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set():
                break
            running.add(asyncio.create_task(_guarded(one, stop)))
        try:
            await asyncio.wait_for(stop.wait(), timeout=TICK_S)
        except TimeoutError:
            continue
    if running:
        await asyncio.gather(*running, return_exceptions=True)


async def _look(offered: dict[uuid.UUID, float]) -> list[_Due]:
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    found: list[_Due] = []
    for tenant_id in await list_runnable_tenant_ids():
        try:
            if time.monotonic() - offered.get(tenant_id, -OFFER_EVERY_S) >= OFFER_EVERY_S:
                offered[tenant_id] = time.monotonic()
                await _offer(tenant_id)
            found += await due_sources(tenant_id, dt.datetime.now(dt.UTC))
        except Exception as exc:
            logger.warning("own: no sources for tenant %s: %s", tenant_id, type(exc).__name__)
    random.shuffle(found)
    return found


async def _offer(tenant_id: uuid.UUID) -> None:
    async with tenant_session(tenant_id) as db:
        await offer(db, tenant_id)


async def _guarded(due: _Due, stop: asyncio.Event) -> None:
    """A pass, for no longer than one may take. Nothing can end a feed that catches its
    cancellation: it goes on alone, and what it says is not listened to."""
    tenant_id, member_id, source_id = due
    one = _Pass(tenant_id, member_id, source_id, dt.datetime.now(dt.UTC), stop)
    reading = asyncio.create_task(one.run())
    try:
        if not await _ended(reading, stop):
            late = not stop.is_set()
            reading.cancel()
            await asyncio.wait({reading}, timeout=GRACE_S)
            if not reading.done():
                logger.warning("own: source %s does not end and is let go", source_id)
                _LET_GO[source_id] = reading
                reading.add_done_callback(lambda task: _at_last(source_id, task))
            if not reading.done() or reading.cancelled():
                await one.give_up(late=late)
                return
        done = reading.result()
    except Exception as exc:
        # The claim keeps it from being tried at once.
        logger.warning("own: source %s failed: %s", source_id, type(exc).__name__)
        return
    finally:
        reading.cancel()
    logger.info("own: source %s: %d page(s), problem %s", source_id, done.pages, done.problem)


async def _ended(reading: asyncio.Task[PassResult], stop: asyncio.Event) -> bool:
    """Whether it did by itself: in its time, or soon after everything is to stop."""
    stopped = asyncio.create_task(stop.wait())
    try:
        first = asyncio.FIRST_COMPLETED
        await asyncio.wait({reading, stopped}, timeout=LONGEST_PASS_S, return_when=first)
        if stop.is_set():
            await asyncio.wait({reading}, timeout=GRACE_S)
    finally:
        stopped.cancel()
    return reading.done()


def _at_last(source_id: uuid.UUID, task: asyncio.Task[PassResult]) -> None:
    _LET_GO.pop(source_id, None)
    # Looked at, or the event loop would log it with its text.
    if not task.cancelled():
        task.exception()


__all__ = ["PassResult", "due_sources", "night_of", "run_own_sync", "sync_own"]
