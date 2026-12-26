"""Asking the map: how often one may, and the one way for the run of an agent.

A run has no more of either limit than the person it asks for has with the app: both
count for them together. A run nobody of the organisation asked for has its agent's.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.data_rights.touched import read_by, store_notes, take_over
from oc8.db.session import tenant_session
from oc8.guardrails.setup_audit import at_once, take_within
from oc8.world.read import Marks
from oc8.world.sight import WorldSight, world_sight
from oc8.world.ways import _everything

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker

#: How many queries one person may send, each of which asks a system.
QUERIES_PER_WINDOW: Final = 20
QUERY_WINDOW_S: Final = 60.0
_queries: dict[uuid.UUID, deque[float]] = {}
#: How many questions that ask a system with a person's own login they may have open at
#: the same time.
QUESTIONS_AT_ONCE: Final = 3
#: Longer than any takes. After that the place of one whose process died is free.
QUESTION_LASTS_S: Final = 60.0
#: What a refused one is told to wait: most are answered by then.
SOON_S: Final = 2


@asynccontextmanager
async def question_place(
    sight: WorldSight, *, agent_id: uuid.UUID | None, most: int = QUESTIONS_AT_ONCE
) -> AsyncIterator[bool]:
    """One of the places of the person for one question, if it may ask a system with their
    own login; without a person, of the agent, whatever it asks. False: all are taken,
    which tells nothing of the map."""
    whose = sight.member_id if sight.own else None
    if sight.member_id is None:
        whose = agent_id
    if whose is None:
        yield True
        return
    key = f"oc8:world_questions:{whose}"
    async with at_once(key, name="map-question", most=most, lasts_s=QUESTION_LASTS_S) as taken:
        yield taken


async def take_query(
    asker: Asker,
    *,
    agent_id: uuid.UUID | None,
    most: int = QUERIES_PER_WINDOW,
    count: Callable[..., Awaitable[int | None]] = take_within,
) -> int | None:
    """Count a query (`ways.run_query`) of the person, or without one of the agent,
    before anything is looked up: that there are too many tells nothing of what was asked
    about. Returns the seconds to wait if there are."""
    whose = asker.member_id or agent_id
    if whose is None:
        return None  # who sees nothing asks no system
    return await count(
        f"oc8:world_queries:{whose}",
        _queries,
        whose,
        name="map-query",
        most=most,
        window_s=QUERY_WINDOW_S,
    )


@dataclass(frozen=True)
class Asked[T]:
    """What the map answered a run. Whoever hands any of it on, also that there is
    nothing, marks the run first (`mark_run`)."""

    #: None: nothing the asker may see, or `busy_for`.
    answer: T | None
    made_from: Marks
    #: The systems that did not answer: of these there may be something all the same.
    silent: list[str] = field(default_factory=list)
    by_own_login: bool = False
    #: Not asked, as too many questions are open: the seconds to wait.
    busy_for: int | None = None


async def ask_map[T](
    run: m.AgentRun,
    agent: m.Agent,
    read: Callable[[AsyncSession, WorldSight], Awaitable[T]],
) -> Asked[T]:
    """What `read`, a reader of `world.read` or `world.ways`, finds for whoever `run`
    asks for.

    **The caller owes the mark:** `mark_run` with `made_from`, before the model or anybody
    else gets a word of the answer, and just so when it is empty or None. It is not done
    here, as this has a session of its own and must not wait for the run's.

    That session is new because a question with an own login gives its connection back
    while a system is asked, which one that has written may not (`db.session.lendable`).
    It sees what is stored, so nothing `run` has yet to commit. A `read` that runs a query
    commits it first, to hold no connection meanwhile."""
    return await _cancelled_once(_ask(run, agent, read))


async def _cancelled_once[T](work: Coroutine[Any, Any, T]) -> T:
    """`work`, which is told once that it was given up, and waited for. SQLAlchemy (2.0.52,
    `_ConnectionRecord._checkin_failed`) counts a connection as taken for good if a second
    cancel comes while the pool closes it because of the first."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        task.cancel()
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({task})
        raise


async def _ask[T](
    run: m.AgentRun,
    agent: m.Agent,
    read: Callable[[AsyncSession, WorldSight], Awaitable[T]],
) -> Asked[T]:
    # Deferred: both reach modules that import the map.
    from oc8.connections.login import asker_with_own_login
    from oc8.data_rights.asker import resolve_asker

    async with tenant_session(run.tenant_id) as db:
        asker = await resolve_asker(db, run)
        own_login = await asker_with_own_login(db, run, asker) is not None
        sight = await world_sight(db, asker=asker, agent=agent, own_login=own_login)
        async with question_place(sight, agent_id=run.agent_id) as taken:
            if not taken:
                return Asked(None, frozenset(), busy_for=SOON_S)
            answer: Any = await read(db, sight)
    made_from: Marks = frozenset()
    if answer is not None:
        if not hasattr(answer, "made_from"):
            raise TypeError(f"{type(answer).__name__} does not say what it was made from")
        made_from = answer.made_from
    return Asked(
        answer,
        # What is made from nothing says what there is not.
        made_from or _everything(sight),
        sorted(sight.silent.union(getattr(answer, "silent", ()))),
        sight.by_own_login or getattr(answer, "by_own_login", False),
    )


async def mark_run(db: AsyncSession, run: m.AgentRun, asker: Asker, made_from: Marks) -> None:
    """Note on `run` what an answer of the map was made from (`Asked.made_from`), on the
    run's own session. Ends its transaction, as `store_notes` does, but not that of the
    in-process engine."""
    from oc8.runtime.agent_status import holds_run_slot

    readers = read_by(run.agent_id, made_from)
    await take_over(db, run, made_from, readers=readers, unasked=asker.unasked)
    if not holds_run_slot(db):
        await store_notes(db, run)
