"""Reads the company's directory once a day, or when an administrator asks.

A reading claims the source, takes a token, asks the capa, and stores: each in a
transaction of its own, and none is open while the directory is asked. What came is taken
for the whole only once it has ended, in one transaction that still finds the claim. One
that breaks off changes nothing but when it is tried again.

Fewer than half of the people known before look like a mistake there. They are not taken
over until an administrator has said so (`source.accept`).

The same job tells who manages the members that the list is another one now
(`tell_changed_over`).

No name, address or error text reaches a log line: of an error only its class.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import Text, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.lists import one_of
from oc8.db.session import tenant_session
from oc8.directory import texts
from oc8.directory.contract import DirectoryLogin, Person
from oc8.directory.hiding import one_at_a_time
from oc8.directory.read import switched_on
from oc8.directory.source import (
    Way,
    anybody_hidden,
    fetched_people,
    first_reading_ahead,
    forget,
    is_claimed,
    is_registered,
    note_change_over,
    place_of,
    state_of,
    way,
)
from oc8.directory.store import FetchedPerson, replace_fetched
from oc8.events.sources import backoff_seconds
from oc8.oauth import tokens
from oc8.world.own.contract import Busy, ScopeMissing

logger = logging.getLogger(__name__)

EVERY: Final = dt.timedelta(days=1)
#: How long a reading may take. The claim outlasts it: after a crash it runs out.
LONGEST_S = 600.0
CLAIM: Final = dt.timedelta(minutes=15)
#: One that says more has failed.
MOST_FETCHED = 500_000
#: How long a directory may ask to be left alone.
LONGEST_PAUSE_S: Final = 6 * 3600
#: How long a notice waits for the first reading, so that it comes with the list one sees.
LONGEST_WAIT: Final = dt.timedelta(hours=1)
#: How many are read at once, and how often is looked for what is due.
AT_ONCE: Final = 4
TICK_S = 15.0
#: After so many people everything else in the process gets a turn.
_TURN: Final = 200


class _Lost(Exception):
    """The source is not this reading's any more."""


@dataclass(frozen=True)
class _Claim:
    tenant_id: uuid.UUID
    id: uuid.UUID
    began: dt.datetime
    way: Way
    place: str


async def read_directory(tenant_id: uuid.UUID, *, now: dt.datetime) -> str | None:
    """The state it ended in. None: it is not due, somebody else reads it, or it was
    switched off meanwhile."""
    claim = await _claimed(tenant_id, now)
    state: str | None
    if claim is None:
        return None
    try:
        try:
            state = await _take_over(claim, await _everybody(claim))
        except _Lost:
            raise
        except ScopeMissing:
            state = "needs_consent"
            await _leave(claim, state=state, next_at=now + EVERY, failures=0)
        except Exception as exc:
            logger.warning("directory: tenant %s failed: %s", tenant_id, type(exc).__name__)
            state = "failed"
            asked = exc.retry_after_s if isinstance(exc, Busy) else None
            await _leave(claim, asked or 0)
    except _Lost:
        return None
    except asyncio.CancelledError:
        # Everything stops. The next process need not wait for the claim to run out.
        await asyncio.shield(_let_go(claim))
        raise
    if state is not None:
        logger.info("directory: tenant %s: %s", tenant_id, state)
    return state


async def _claimed(tenant_id: uuid.UUID, now: dt.datetime) -> _Claim | None:
    async with tenant_session(tenant_id) as db:
        # Mostly it is not due, and nobody has to wait for that.
        if not await switched_on(db, tenant_id) or not _is_due(await state_of(db, tenant_id), now):
            return None
        await one_at_a_time(db, tenant_id)
        row = await state_of(db, tenant_id)
        if not await switched_on(db, tenant_id) or not _is_due(row, now):
            return None
        found = await way(db, tenant_id)
        if found is None:
            return None
        place = place_of(found.login)
        if row is not None and row.place != place:
            # Nobody said that it leads to another company now.
            await forget(db, tenant_id)
            row = None
        if row is None:
            row = m.DirectorySource(tenant_id=tenant_id, state="waiting", failures=0)
            db.add(row)
        row.login_id, row.place = found.login.id, place
        row.claim, row.claimed_until = uuid.uuid4(), now + CLAIM
        return _Claim(tenant_id, row.claim, now, found, place)


def _is_due(row: m.DirectorySource | None, now: dt.datetime) -> bool:
    if row is None:
        return True
    return not is_claimed(row, now) and (row.next_at is None or row.next_at <= now)


async def _everybody(claim: _Claim) -> list[Person]:
    async with asyncio.timeout(LONGEST_S):
        token = await tokens.get_access_token_apart(
            tenant_id=claim.tenant_id, connection_id=claim.way.login.id
        )
        found: dict[str, Person] = {}
        stream: Any = claim.way.registered.source.people(DirectoryLogin(token))
        try:
            async for one in stream:
                if not isinstance(one, Person):
                    raise TypeError("not of the contract")
                found[one.subject] = one
                if len(found) > MOST_FETCHED:
                    raise OverflowError("too many")
                if len(found) % _TURN == 0:
                    await asyncio.sleep(0)
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()
    return list(found.values())


async def _take_over(claim: _Claim, persons: list[Person]) -> str | None:
    """None: the capa was switched off meanwhile. The list stays as it is."""
    # As it is counted afterwards: without those whose name cannot be shown.
    named = [one for one in persons if texts.fetched(one.name) is not None]
    async with tenant_session(claim.tenant_id) as db:
        row = await _held(db, claim)
        if not await is_registered(db):
            row.accepted, row.claim, row.claimed_until = None, None, None
            return None
        known = await fetched_people(db, claim.tenant_id)
        is_accepted = row.accepted is not None and len(named) >= row.accepted
        row.accepted, row.claim, row.claimed_until = None, None, None
        row.failures, row.next_at = 0, claim.began + EVERY
        if 2 * len(named) < known and not is_accepted:
            row.state, row.found = "asks", len(named)
        else:
            row.state, row.found, row.read_at = "ready", None, claim.began
            members = await _members(db, claim, [one.subject for one in named])
            await replace_fetched(
                db,
                claim.tenant_id,
                claim.way.key,
                [
                    FetchedPerson(
                        one.subject,
                        one.name,
                        one.department,
                        one.job_title,
                        members.get(one.subject.lower(), frozenset()),
                    )
                    for one in named
                ],
            )
            await note_change_over(db, claim.tenant_id, known_before=known)
        state = row.state
    left_out = len(persons) - len(named)
    logger.info(
        "directory: tenant %s: %d read, %d left out, %d known before",
        claim.tenant_id,
        len(persons),
        left_out,
        known,
    )
    return state


async def _members(
    db: AsyncSession, claim: _Claim, subjects: list[str]
) -> dict[str, frozenset[uuid.UUID]]:
    """Who signed in to each: by the subject of a member's own login, and by nothing else."""
    login, member = m.OAuthConnection, m.OrgMember
    subject = func.lower(login.provider_metadata["subject"].astext, type_=Text)
    found = await db.execute(
        select(subject, member.id)
        .join(member, member.id == login.owner_member_id)
        .where(
            login.tenant_id == claim.tenant_id,
            login.provider == claim.way.login.provider,
            login.grant_type == "authorization_code",
            login.status != "revoked",
            member.tenant_id == claim.tenant_id,
            member.deleted_at.is_(None),
            one_of(subject, {one.lower() for one in subjects}),
        )
    )
    members: dict[str, frozenset[uuid.UUID]] = {}
    for one, member_id in found.tuples():
        members[one] = members.get(one, frozenset()) | {member_id}
    return members


async def _leave(claim: _Claim, wait_s: float = 0, **fields: Any) -> None:
    """Without `fields`: it failed, and is tried again."""
    async with tenant_session(claim.tenant_id) as db:
        row = await _held(db, claim)
        if not fields:
            failures = row.failures + 1
            wait = max(backoff_seconds(failures), min(wait_s, LONGEST_PAUSE_S))
            again = claim.began + dt.timedelta(seconds=wait)
            fields = {"state": "failed", "failures": failures, "next_at": again}
        for name in ("claim", "claimed_until", "found", "accepted"):
            setattr(row, name, None)
        for name, value in fields.items():
            setattr(row, name, value)


async def _let_go(claim: _Claim) -> None:
    try:
        async with tenant_session(claim.tenant_id) as db:
            row = await _held(db, claim)
            row.claim = row.claimed_until = None
    except Exception as exc:
        logger.warning(
            "directory: tenant %s keeps its claim: %s", claim.tenant_id, type(exc).__name__
        )


async def _held(db: AsyncSession, claim: _Claim) -> m.DirectorySource:
    """The source, if it is still this reading's, and the directory on, and its login
    leads where it did."""
    await one_at_a_time(db, claim.tenant_id)
    row = await state_of(db, claim.tenant_id)
    login = await db.get(m.OAuthConnection, claim.way.login.id)
    if (
        row is None
        or row.claim != claim.id
        or login is None
        or place_of(login) != claim.place
        or not await switched_on(db, claim.tenant_id)
    ):
        raise _Lost
    return row


# ------------------------------------------------------- that it is another list now


async def tell_changed_over(tenant_id: uuid.UUID, *, now: dt.datetime) -> None:
    """Tell of the change that was noted (`source.note_change_over`), if there is one. Its
    row goes with the notices, in one transaction: what breaks off is told the next time.
    One that was noted meanwhile stays, and is told instead."""
    from oc8.notifications.events import member_managers, on_directory_changed_over

    row = m.DirectoryChangedOver
    async with tenant_session(tenant_id) as db:
        changed_at = await db.scalar(select(row.changed_at).where(row.tenant_id == tenant_id))
        if changed_at is None:
            return
        if now - changed_at < LONGEST_WAIT and await first_reading_ahead(db, tenant_id):
            return
        managers = []
        if await anybody_hidden(db, tenant_id):
            # Takes long where there are many members. Nothing is held meanwhile.
            managers = await member_managers(db, tenant_id)
        # A restore replaces the members, whom a notice needs, before it notes the change:
        # each would wait for the other.
        await one_at_a_time(db, tenant_id)
        mine = await db.scalar(
            delete(row)
            .where(row.tenant_id == tenant_id, row.changed_at == changed_at)
            .returning(row.tenant_id)
        )
        if mine is not None:
            await on_directory_changed_over(db, tenant_id, managers)


# ------------------------------------------------------------------------ the runner


async def run_directory_sync(stop: asyncio.Event) -> None:
    """Read what is due until `stop` is set, a few organisations at a time."""
    from oc8.triggers.scheduler import list_runnable_tenant_ids

    running: dict[uuid.UUID, asyncio.Task[None]] = {}
    places = asyncio.Semaphore(AT_ONCE)
    try:
        while not stop.is_set():
            try:
                tenants = await list_runnable_tenant_ids()
            except Exception as exc:
                logger.error("directory: looking for due ones failed: %s", type(exc).__name__)
                tenants = []
            running = {tenant: task for tenant, task in running.items() if not task.done()}
            for tenant in tenants:
                if tenant not in running:
                    running[tenant] = asyncio.create_task(_guarded(tenant, places))
            try:
                await asyncio.wait_for(stop.wait(), timeout=TICK_S)
            except TimeoutError:
                continue
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


async def _guarded(tenant_id: uuid.UUID, places: asyncio.Semaphore) -> None:
    async with places:
        try:
            await read_directory(tenant_id, now=dt.datetime.now(dt.UTC))
        except Exception as exc:
            # The claim keeps it from being tried at once.
            logger.warning("directory: tenant %s failed: %s", tenant_id, type(exc).__name__)
        try:
            await tell_changed_over(tenant_id, now=dt.datetime.now(dt.UTC))
        except Exception as exc:
            logger.warning("directory: tenant %s was not told: %s", tenant_id, type(exc).__name__)


__all__ = ["read_directory", "run_directory_sync", "tell_changed_over"]
