"""The short overview an agent gets along with a record it works on: what the record
belongs to, how much of what names it is open, and what happened last.

Nobody asked for it, so it must hide the run from nobody. Whoever sees a run may see all
it has read, so the overview is made only of areas the run has read already
(`_already_read`): what it says needs no mark the run does not have. Within these it says
what the map would say to whoever the run asks for, from releases alone: no system is
asked. Of everything else it says only, and always, that `world_look` may show more.

Where that is nothing, it says nothing, not that there is something it does not tell.

It is added to what the model reads, never to what is stored of the call. It never
raises, takes no longer than `MOST_S`, and leaves nothing behind but the note that the
run has it.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import math
import time
import uuid
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState

from oc8 import models as m
from oc8.agent.rehearsal import is_rehearsal
from oc8.data_rights.touched import (
    entries_of,
    is_unasked,
    of_a_release,
    reader_and_entry,
    readers_of,
    system_key,
)
from oc8.db.lists import one_of
from oc8.db.savepoints import contained
from oc8.runtime.fencing import fence, one_line
from oc8.world import touches

if TYPE_CHECKING:
    from oc8.data_rights.asker import Asker
    from oc8.world.read import Marks
    from oc8.world.sight import WorldSight
    from oc8.world.ways import Glance, Last

logger = logging.getLogger(__name__)

#: In a run's context: the records it has an overview of, as `_key` names them.
TOLD_KEY: Final = "world_overviews"
#: The longest a call waits for one, in seconds.
MOST_S: Final = 0.3
#: How much less than what is left the database was last told, at the most.
_SLACK_S: Final = 0.05
#: The most characters of an overview, without the lines of the fence.
MOST_CHARS: Final = 600
_NAME_CHARS: Final = 60


async def overview_for(
    db: AsyncSession,
    *,
    run: m.AgentRun | None,
    agent: m.Agent,
    conn: m.McpConnection | None,
    login: uuid.UUID | None,
    tool: str,
    arguments: Mapping[str, Any],
    result: str,
    ctx: dict[str, Any] | None = None,
) -> str | None:
    """What to add for the model to the result of a call that worked, once for each run
    and record; None: nothing. The call as `touches.note_touch` takes it, `result` as it
    came. `ctx`: the copy of the run's context that the caller stores as a whole."""
    if run is None or conn is None or login is None or is_rehearsal(run):
        return None
    try:
        record = touches.one_record(conn, tool, arguments, result)
        if record is None:
            return None
        return await _overview(db, run, agent, conn, login, record, ctx)
    except Exception as exc:
        # By its class only: a message may quote the record.
        logger.warning("no overview of a record: %s", type(exc).__name__)
        return None


class _TooLate(Exception):
    pass


def _in_time(aside: AsyncSession) -> None:
    """No statement of `aside` begins after `MOST_S`, and one that would run beyond the
    database ends itself: nothing is cancelled from outside. Its savepoint, which is
    rolled back, takes the setting with it."""
    ends, told = time.monotonic() + MOST_S - _SLACK_S, math.inf

    def before(state: ORMExecuteState) -> None:
        nonlocal told
        left = ends - time.monotonic()
        if left <= 0:
            raise _TooLate
        if told - left > _SLACK_S:
            told = left
            limit = func.set_config("statement_timeout", f"{math.ceil(left * 1000)}ms", True)
            state.session.connection().execute(select(limit))

    event.listen(aside.sync_session, "do_orm_execute", before)


def with_overview(output: str, *told: str | None) -> str:
    """`output` and what oc8 itself has to say along with it."""
    return "\n".join([output, *(one for one in told if one is not None)])


async def _overview(
    db: AsyncSession,
    run: m.AgentRun,
    agent: m.Agent,
    conn: m.McpConnection,
    login: uuid.UUID,
    record: touches.Record,
    ctx: dict[str, Any] | None,
) -> str | None:
    await db.flush()
    # A session of its own on the same connection: what it loads replaces nothing the run
    # works with, and its savepoint is always rolled back.
    own = AsyncSession(await db.connection(), join_transaction_mode="create_savepoint")
    async with own as aside:
        _in_time(aside)
        if not await _is_there(aside, run, conn, record):
            return None
        place = await touches.place_of_call(aside, conn, login)
        if place is None:
            return None
        key = _key(*place, *record)
        if key in ((run.context if ctx is None else ctx) or {}).get(TOLD_KEY, ()):
            return None
        said = await _said(aside, run, agent, (*place, *record))
    if said is None or not await _first_time(db, run, key, ctx):
        return None
    return said


async def _is_there(
    db: AsyncSession, run: m.AgentRun, conn: m.McpConnection, record: touches.Record
) -> bool:
    """Whether the map has such a record, in an area the run has read, wherever its system
    is: nothing else could be told of. Before all the questions whose answer costs more."""
    ref, source = m.WorldRef, m.WorldSource
    entity, record_id = record
    found = await db.scalar(
        select(ref.id)
        .join(source, source.id == ref.source_id)
        .where(source.tenant_id == run.tenant_id, source.system_key == system_key(conn))
        .where(ref.entity == entity, ref.record_id == record_id)
        .where(one_of(ref.entry, entries_of(run.context)))
        .limit(1)
    )
    return found is not None


def _key(*record: str) -> str:
    return hashlib.sha256("\0".join(record).encode()).hexdigest()[:16]


async def _first_time(
    db: AsyncSession, run: m.AgentRun, key: str, ctx: dict[str, Any] | None
) -> bool:
    from oc8.runtime.run_context import append_once

    if ctx is not None:
        ctx[TOLD_KEY] = [*ctx.get(TOLD_KEY, ()), key]
        return True
    async with contained(db):
        return await append_once(db, run, TOLD_KEY, key)


async def _said(
    db: AsyncSession, run: m.AgentRun, agent: m.Agent, record: tuple[str, str, str, str]
) -> str | None:
    # Deferred, here and below: they reach the runtimes, which import this module.
    from oc8.data_rights.asker import resolve_asker
    from oc8.world import ways
    from oc8.world.sight import world_sight

    asker = await resolve_asker(db, run)
    if asker.outside:
        return None
    may_tell = _already_read(run, asker)
    if not may_tell:
        return None
    sight = await world_sight(db, asker=asker, agent=agent, own_login=False)
    sight = _within(sight, may_tell)
    found = await ways.glance(db, sight, record)
    if found is None or not found.made_from <= may_tell:
        return None
    return _text(found)


def _already_read(run: m.AgentRun, asker: Asker) -> Marks:
    """The entries the run could be marked with once more and stay as it is. A mark hides
    a run by an entry it did not have, by one more who read an entry (`touched.Sight`),
    and by `UNASKED_KEY`: so not what only another agent read, and nothing in a run nobody
    asked for that does not say so. An entry nobody known read hides it already."""
    if asker.unasked and not is_unasked(run.context):
        return frozenset()
    read_here = {
        entry
        for by, entry in map(reader_and_entry, readers_of(run.context))
        if by in (None, run.agent_id)
    }
    return frozenset(
        entry for entry in entries_of(run.context) if not of_a_release(entry) or entry in read_here
    )


def _within(sight: WorldSight, entries: Marks) -> WorldSight:
    """What `sight` opens of these entries."""
    return replace(
        sight,
        entries={source_id: some & entries for source_id, some in sight.entries.items()},
        marks=sight.marks & entries,
    )


# ------------------------------------------------------------------------ how it is told


def _text(found: Glance) -> str | None:
    """None: there is nothing to say."""
    said = (
        f"Company overview of this record (ref {found.ref_id}), only of the areas this run "
        "has read so far; world_look may show more."
    )
    names = [{"kind": kind, "name": one_line(name, _NAME_CHARS)} for kind, name in found.belongs_to]
    told = {
        "open": {
            kind: f"{many} or more" if found.more_open else many
            for kind, many in found.open.items()
        },
        "belongs_to": names,
        "last": _happened(found.last) if found.last else None,
    }
    while len(inside := _json(told)) > MOST_CHARS - len(said):
        # The least important first.
        if len(names) > 1:
            names.pop()
        else:
            told.popitem()
    if not any(told.values()):
        return None
    return f"{said}\n{fence(inside, tag='tool_output')}"


def _happened(last: Last) -> dict[str, Any]:
    said = {
        "at": last.at.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%MZ"),
        "what": last.what,
        "kind": last.kind,
        "name": last.name,
        "field": last.field,
        "new": last.new,
        "by_agent": last.by_agent or None,
    }
    return {
        name: value if isinstance(value, bool | int | float) else one_line(str(value), _NAME_CHARS)
        for name, value in said.items()
        if value not in (None, "")
    }


def _json(told: Mapping[str, Any]) -> str:
    some = {name: value for name, value in told.items() if value}
    return json.dumps(some, ensure_ascii=False, separators=(",", ":"), default=str)


__all__ = ["MOST_CHARS", "TOLD_KEY", "overview_for", "with_overview"]
