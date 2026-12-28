"""Asking the map: how often one may, and the one way for the run of an agent.

A run has no more of either limit than the person it asks for has with the app: both
count for them together. A run nobody of the organisation asked for has its agent's, and
all the outside people an agent talks to have one of their own.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as NoFreeConnection
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.audit.chain import has_staged_events
from oc8.data_rights.touched import read_by, store_notes, take_over
from oc8.db.session import NotLendable, bind_when_next_used, lendable, tenant_session
from oc8.guardrails.setup_audit import at_once, take_within
from oc8.world.own import whose
from oc8.world.read import Marks, everything
from oc8.world.sight import WorldSight, world_sight
from oc8.world.ways import UNCOUNTED

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker

#: How many queries one person may send, each of which asks a system.
QUERIES_PER_WINDOW: Final = 20
QUERY_WINDOW_S: Final = 60.0
_queries: dict[uuid.UUID, deque[float]] = {}
_outside_queries: dict[uuid.UUID, deque[float]] = {}
#: How many questions that ask a system with a person's own login they may have open at
#: the same time.
QUESTIONS_AT_ONCE: Final = 3
#: Longer than any takes. After that the place of one whose process died is free.
QUESTION_LASTS_S: Final = 60.0
#: What a refused one is told to wait: most are answered by then.
SOON_S: Final = 2
_HOLDS_A_LOCK: Final = text(
    "SELECT EXISTS (SELECT FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid())"
)


@asynccontextmanager
async def question_place(
    sight: WorldSight,
    *,
    agent_id: uuid.UUID | None,
    outside: bool = False,
    heavy: bool = False,
) -> AsyncIterator[bool]:
    """One of the places of the person for one question, if it may ask a system with their
    own login or is `heavy` for the database alone; without a person, of the agent, whatever
    it asks, or of the `outside` people it talks to. False: all are taken, which tells
    nothing of the map."""
    whose = str(sight.member_id) if sight.member_id and (sight.own or heavy) else None
    if sight.member_id is None and agent_id is not None:
        whose = f"{agent_id}:outside" if outside else str(agent_id)
    if whose is None:
        yield True
        return
    key = f"oc8:world_questions:{whose}"
    places = at_once(key, name="map-question", most=QUESTIONS_AT_ONCE, lasts_s=QUESTION_LASTS_S)
    async with places as taken:
        yield taken


@asynccontextmanager
async def own_place(member_id: uuid.UUID) -> AsyncIterator[bool]:
    """One of the places of a member for a question about what is their own
    (`world.own.read`), beside those for the map: a thing's page asks for both."""
    key = f"oc8:own_questions:{member_id}"
    places = at_once(key, name="own-question", most=QUESTIONS_AT_ONCE, lasts_s=QUESTION_LASTS_S)
    async with places as taken:
        yield taken


async def take_query(asker: Asker, *, agent_id: uuid.UUID | None) -> int | None:
    """Count a query (`ways.run_query`) of the person, or without one of the agent, or of
    the outside people it talks to, before anything is looked up: that there are too many
    tells nothing of what was asked about. Returns the seconds to wait if there are."""
    whose = asker.member_id or agent_id
    if whose is None:
        return None  # who sees nothing asks no system
    return await take_within(
        f"oc8:world_queries:{whose}{':outside' if asker.outside else ''}",
        _outside_queries if asker.outside else _queries,
        whose,
        name="map-query",
        most=QUERIES_PER_WINDOW,
        window_s=QUERY_WINDOW_S,
    )


class AsAsked(TypedDict):
    """As whom the map is asked (`watch.whom.sight_of_run`), as `run_query`, `offered` and
    `system_map` of `world.ways` take it."""

    asker: Asker
    agent: m.Agent
    run: m.AgentRun
    own_login: bool


@dataclass(frozen=True)
class Asked[T]:
    """What the map answered a run, which is marked with it."""

    #: None: nothing the asker may see, or `busy_for`.
    answer: T | None
    made_from: Marks
    #: The systems that did not answer: of these there may be something all the same.
    silent: list[str] = field(default_factory=list)
    by_own_login: bool = False
    #: No answer, as there are too many questions or queries: the seconds to wait.
    busy_for: int | None = None


async def ask_map[T](
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    read: Callable[[AsyncSession, WorldSight, AsAsked], Awaitable[T]],
    *,
    query: bool = False,
    own: bool = False,
) -> Asked[T]:
    """What `read`, a reader of `world.read` or `world.ways`, finds for whoever `run`
    asks for. `run` is marked with what it was made from before this returns, also where
    the map has nothing.

    `db` is the run's session. In a request its transaction ends here, as with `mark_run`;
    that of the in-process engine does not. `read` gets another: a question with an own
    login gives its connection back while a system is asked, which a session that has
    written may not (`db.session.lendable`). It sees what is stored, so nothing `run` has
    yet to commit.

    `query`: `read` is `ways.run_query`, which is counted and has sessions of its own. The
    one `read` gets is bound to no organisation then, and finds nothing. Without it
    `run_query` raises.

    `own`: `read` is for what is the asker's own (`own.tools`), which has places of its own.

    Put no time limit around this and go on with `db`: a cancel may cut `db` off in the
    statement that marks the run."""
    return await _cancelled_once(_ask_and_mark(db, run, agent, read, query, own))


async def _cancelled_once[T](work: Coroutine[Any, Any, T]) -> T:
    """`work`, which is told once that it was given up, and waited for. SQLAlchemy (2.0.52,
    `_ConnectionRecord._checkin_failed`) counts a connection as taken for good if a second
    cancel comes while the pool closes it because of the first. `work` must not swallow
    the cancel: nothing limits how long it is waited for."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        raise


async def _ask_and_mark[T](
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    read: Callable[[AsyncSession, WorldSight, AsAsked], Awaitable[T]],
    query: bool,
    own: bool,
) -> Asked[T]:
    try:
        async with _connection_given_back(db):
            asker, asked = await _ask(run, agent, read, query, own)
    except NoFreeConnection:
        return _busy(SOON_S)
    if asked.busy_for is None:
        try:
            await mark_run(db, run, asker, asked.made_from)
        except NoFreeConnection:
            # `db` has none, as its transaction had ended: before the mark, which is
            # missing then, or with it. The answer is not handed out.
            bind_when_next_used(db, run.tenant_id)
            return _busy(SOON_S)
    return asked


@asynccontextmanager
async def _connection_given_back(db: AsyncSession) -> AsyncIterator[None]:
    """While the question is asked `db` holds no connection, unless something would be
    stored too early or lost by that: also an event of the audit or a lock, which
    `lendable` does not notice. The mark ends the transaction afterwards. The
    session of the in-process engine is not even asked: a forced stop would cut it off
    in a statement, and its transaction with it."""
    from oc8.runtime.agent_status import holds_run_slot

    bound = None
    if not holds_run_slot(db) and not has_staged_events(db):
        with contextlib.suppress(NotLendable):
            bound = await lendable(db)
    if bound is not None and not await db.scalar(_HOLDS_A_LOCK):
        await db.commit()
        # Whatever comes of the question, the caller goes on with a session that is bound.
        bind_when_next_used(db, bound)
    yield


async def _ask[T](
    run: m.AgentRun,
    agent: m.Agent,
    read: Callable[[AsyncSession, WorldSight, AsAsked], Awaitable[T]],
    query: bool,
    own: bool,
) -> tuple[Asker, Asked[T]]:
    # Deferred: both reach modules that import the map.
    from oc8.connections.login import asker_with_own_login
    from oc8.data_rights.asker import resolve_asker
    from oc8.world.watch.whom import sight_of_run

    async with tenant_session(run.tenant_id) as db:
        asker = await resolve_asker(db, run)
        # The run still answers to `asker`, by whom it is counted and marked.
        sees = asker if own else await sight_of_run(db, run, agent, asker)
        own_login = await asker_with_own_login(db, run, asker) is not None
        through_oscar = own and await whose.whose_own(db, run, agent, asker) is not None
        sight = await world_sight(
            db, asker=sees, agent=agent, own_login=own_login, through_oscar=through_oscar
        )
        if own and sight.member_id is not None:
            place = own_place(sight.member_id)
        else:
            # Its own places, not those of its owner, who may be looking just now.
            asks = sight if sees == asker else replace(sight, member_id=None)
            place = question_place(asks, agent_id=run.agent_id, outside=asker.outside)
        async with place as taken:
            if not taken:
                return asker, _busy(SOON_S)
            if query:
                # The count and the system may take their time.
                await db.commit()
                if (wait := await take_query(asker, agent_id=run.agent_id)) is not None:
                    return asker, _busy(wait)
            who = AsAsked(asker=sees, agent=agent, run=run, own_login=own_login)
            uncounted = UNCOUNTED.set(not query)
            try:
                answer: Any = await read(db, sight, who)
            finally:
                UNCOUNTED.reset(uncounted)
    made_from: Marks = frozenset()
    if answer is not None:
        if not hasattr(answer, "made_from"):
            raise TypeError(f"{type(answer).__name__} does not say what it was made from")
        made_from = answer.made_from
    return asker, Asked(
        answer,
        # What is made from nothing says what the map has not: of what is their own it says
        # so itself (`own.read`).
        made_from if own else made_from or everything(sight),
        sorted(sight.silent.union(getattr(answer, "silent", ()))),
        sight.by_own_login or getattr(answer, "by_own_login", False),
    )


def _busy(wait_s: int) -> Asked[Any]:
    return Asked(None, frozenset(), busy_for=wait_s)


async def ask_as_member[T](
    db: AsyncSession,
    tenant_id: uuid.UUID,
    member_id: uuid.UUID,
    read: Callable[[AsyncSession, WorldSight], Awaitable[T]],
) -> Asked[T]:
    """What `read` finds for a member who asks themselves, for a request whose session may
    have written already. `read` gets another session, and `db` holds no connection
    meanwhile where it can do without."""
    from oc8.data_rights.asker import Asker

    async with _connection_given_back(db):
        try:
            async with tenant_session(tenant_id) as own:
                asker = Asker("person", member_id)
                sight = await world_sight(own, asker=asker, agent=None, own_login=True)
                async with question_place(sight, agent_id=None) as taken:
                    if not taken:
                        return _busy(SOON_S)
                    answer: Any = await read(own, sight)
        except NoFreeConnection:
            return _busy(SOON_S)
    return Asked(answer, answer.made_from, sorted(sight.silent), sight.by_own_login)


async def mark_run(db: AsyncSession, run: m.AgentRun, asker: Asker, made_from: Marks) -> None:
    """Note on `run`, on its own session, what a text of the map was made from that comes
    to it by another way than `ask_map`, before anybody gets a word of it. Ends the
    transaction, as `store_notes` does, but not that of the in-process engine."""
    from oc8.runtime.agent_status import holds_run_slot

    readers = read_by(run.agent_id, made_from)
    await take_over(db, run, made_from, readers=readers, unasked=asker.unasked)
    if not holds_run_slot(db):
        await store_notes(db, run)
