"""Who may see what a run made of the data it read: its page, its files, the
notes and lessons it left (`data_rights.touched`).

Always on top of whatever decides whether somebody sees the run or the agent at
all: this only withholds. Administrators are readers like anybody else.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    cast,
    exists,
    false,
    func,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.batches.context import BATCH_SOURCE
from oc8.batches.runs import runs_of_rows
from oc8.connections.causal import causal_ancestors
from oc8.conversations.log import CONVERSATION_COALESCE_PREFIX
from oc8.data_rights.asker import Asker, flow_run_asker
from oc8.data_rights.conversation import ORIGIN_KEY, origin_mark
from oc8.data_rights.releases import agent_in_review, agents_in_review, in_review_sql
from oc8.data_rights.touched import (
    AREAS_KEY,
    COLLEAGUES,
    FLOW_AREAS_KEY,
    NOTHING_READ,
    OUTSIDE_WORDS,
    READ_BY_KEY,
    UNASKED_KEY,
    chain_up,
    closed_entries,
    distinct_entries,
    entries_of,
    flow_agent_runs,
    flows_agent_runs,
    handed_to,
    holds_only,
    is_unasked,
    mark_of,
    may_be_outside,
    member_of,
    named_runs,
    of_systems,
    readers_of,
    run_entries,
    run_is_marked,
    run_mark,
    seen_entries,
    sight,
    started_inside,
)
from oc8.db.lists import one_of
from oc8.departments.repo import seats_of_members
from oc8.runtime.busy import is_conversation_key
from oc8.runtime.person import is_conversation_of_sql, run_columns, whose_run, whose_runs
from oc8.runtime.states import RunState
from oc8.world.own import holds_own


def shared(entries: Collection[str]) -> frozenset[str]:
    """Those nobody's own login read."""
    return frozenset(entry for entry in entries if member_of(entry) is None)


async def seen_of_a_record(
    db: AsyncSession,
    *,
    member_id: uuid.UUID | None,
    entries: Collection[str],
    agent: m.Agent | None,
) -> frozenset[str]:
    """Those of `entries` by which the member may be told of a single record `agent` read:
    what is theirs now, or what they may learn through it."""
    seen = await seen_entries(db, member_id=member_id, entries=entries, agent=agent)
    if agent is not None and await agents_in_review(db, [agent.id]):
        seen |= shared(entries)
    return seen


async def hidden_runs(
    db: AsyncSession, runs: Iterable[m.AgentRun], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those of `runs` (stored ones) whose content the member may not see. They
    see what was read for them: a run of theirs, unless some of it was read for
    nobody's rights (a schedule's, say). In any other they need every entry, on
    their own or because they may ask this agent for all of it (`Sight`); while
    the agent's review runs, only the ones of somebody's own login. What was read
    on such a one in a system that is blocked now is hidden in theirs too."""
    withheld, closed = await _withheld(db, runs, member_id=member_id)
    asked = [
        run.id
        for run in withheld
        if not is_unasked(run.context) and closed.isdisjoint(entries_of(run.context))
    ]
    whose = await whose_runs(db, asked) if member_id is not None else {}
    return frozenset(
        run.id for run in withheld if run.id not in whose or not whose[run.id].is_own(member_id)
    )


async def blocked_among_own(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those `hidden_among` names of the member's own runs for nothing but a block
    (`connections.blocked`): they come back when it ends."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids or member_id is None:
        return frozenset()
    runs = await _marked(db, one_of(m.AgentRun.id, ids))
    withheld, closed = await _withheld(db, runs, member_id=member_id)
    touched = [
        run.id
        for run in withheld
        if not is_unasked(run.context) and not closed.isdisjoint(entries_of(run.context))
    ]
    whose = await whose_runs(db, touched)
    return frozenset(
        run_id for run_id in touched if run_id in whose and whose[run_id].is_own(member_id)
    )


async def closed_runs(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None], *, tenant_id: uuid.UUID
) -> frozenset[uuid.UUID]:
    """Those of the runs with something nobody sees while a block lasts, not even whoever it
    was read for (`closed_entries`)."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids:
        return frozenset()
    holds = {
        run.id: entries_of(run.context) for run in await _marked(db, one_of(m.AgentRun.id, ids))
    }
    closed = await closed_entries(db, tenant_id, frozenset().union(*holds.values()))
    return frozenset(run_id for run_id, entries in holds.items() if entries & closed)


async def closed_flows(
    db: AsyncSession, flow_runs: Collection[m.FlowRun], *, tenant_id: uuid.UUID
) -> frozenset[uuid.UUID]:
    """`closed_runs` for flow runs: by what started one and by the runs of its stages."""
    if not flow_runs:
        return frozenset()
    begun = {run.id: mark_of((run.context or {}).get(FLOW_AREAS_KEY)).entries for run in flow_runs}
    entries = await closed_entries(db, tenant_id, frozenset().union(*begun.values()))
    stages = await flows_agent_runs(db, flow_runs)
    runs = await closed_runs(db, set().union(*stages.values()), tenant_id=tenant_id)
    return frozenset(id_ for id_ in begun if begun[id_] & entries or stages[id_] & runs)


async def _withheld(
    db: AsyncSession, runs: Iterable[m.AgentRun], *, member_id: uuid.UUID | None
) -> tuple[list[m.AgentRun], frozenset[str]]:
    """Those with an entry the member may not see, whosever run it is; and the entries
    nobody sees now (`closed_entries`)."""
    marked = [(run, entries_of(run.context)) for run in runs if entries_of(run.context)]
    if not marked:
        return [], frozenset()
    every = frozenset(entry for _, entries in marked for entry in entries)
    looked = await sight(db, member_id=member_id, entries=every)
    agents = {run.agent_id for run, _ in marked}
    reviewed = await agents_in_review(db, agents)
    withheld = [
        run
        for run, entries in marked
        if not (run.agent_id in reviewed and entries <= looked.seen | shared(entries))
        and not looked.shows(entries, readers_of(run.context), of=run.agent_id)
    ]
    return withheld, looked.closed


async def hidden_among(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """`hidden_runs` by id."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids:
        return frozenset()
    return await hidden_runs(db, await _marked(db, one_of(m.AgentRun.id, ids)), member_id=member_id)


async def for_one_alone(
    db: AsyncSession, run_ids: Iterable[uuid.UUID | None]
) -> dict[uuid.UUID, uuid.UUID | None]:
    """Those of the runs that were told of a member's own appointments or mails, with that
    member: what such a run asks is shown to them and answered by them, and by nobody else
    who answers for its agent. None: it was told of several people's, so nobody's to read."""
    ids = {run_id for run_id in run_ids if run_id is not None}
    if not ids:
        return {}
    alone: dict[uuid.UUID, uuid.UUID | None] = {}
    for run in await _marked(db, one_of(m.AgentRun.id, ids)):
        own = {entry for entry in entries_of(run.context) if holds_own([entry])}
        if own:
            alone[run.id] = member_of(own.pop()) if len(own) == 1 else None
    return alone


async def asked_of_another(db: AsyncSession, run_id: uuid.UUID, member_id: uuid.UUID) -> bool:
    """Whether what the run asks is for one member alone (`for_one_alone`), and not this one."""
    return (await for_one_alone(db, [run_id])).get(run_id, member_id) != member_id


async def _marked(db: AsyncSession, *where: ColumnElement[bool]) -> list[m.AgentRun]:
    """The runs `where` admits that read anything, with only what the rule
    reads: a run's context also holds its transcript."""
    keys = (AREAS_KEY, READ_BY_KEY, UNASKED_KEY)
    rows = await db.execute(
        select(
            m.AgentRun.id,
            m.AgentRun.agent_id,
            m.AgentRun.task_id,
            *(run_mark()[key].label(key) for key in keys),
        ).where(run_is_marked(), *where)
    )
    return [
        m.AgentRun(
            id=row.id,
            agent_id=row.agent_id,
            task_id=row.task_id,
            context={key: getattr(row, key) for key in keys},
        )
        for row in rows
    ]


async def flow_start_hidden(
    db: AsyncSession, flow_run: m.FlowRun, *, member_id: uuid.UUID | None
) -> bool:
    """Whether the event that started the flow run holds data the member may
    not see. While every agent that read it is in review, only what somebody's
    own login read counts, and what an agent released to them for the whole
    system read does not, as in `hidden_runs`."""
    return bool(await _starts_hidden(db, [flow_run], member_id=member_id))


async def _starts_hidden(
    db: AsyncSession, flow_runs: Collection[m.FlowRun], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """`flow_start_hidden` for many flow runs at once."""
    begun = {
        run.id: mark
        for run in flow_runs
        if (mark := mark_of((run.context or {}).get(FLOW_AREAS_KEY))).entries
    }
    if not begun:
        return frozenset()
    every = frozenset(entry for mark in begun.values() for entry in mark.entries)
    looked = await sight(db, member_id=member_id, entries=every)
    agents = {agent for mark in begun.values() for agent in mark.agents}
    reviewed = await agents_in_review(db, agents)
    return frozenset(
        run_id
        for run_id, mark in begun.items()
        if not (
            mark.agents
            and mark.agents <= reviewed
            and mark.entries <= looked.seen | shared(mark.entries)
        )
        and not looked.shows(mark.entries, mark.readers)
    )


async def flow_hidden(
    db: AsyncSession, flow_run: m.FlowRun, *, member_id: uuid.UUID | None
) -> bool:
    """Whether anything the flow run holds is from data the member may not see."""
    return await flow_start_hidden(db, flow_run, member_id=member_id) or bool(
        await hidden_among(db, await flow_agent_runs(db, flow_run), member_id=member_id)
    )


async def stages_hidden(
    db: AsyncSession, flow_runs: Collection[m.FlowRun], *, member_id: uuid.UUID | None
) -> dict[uuid.UUID, frozenset[str]]:
    """By flow run, the stages, in any round, with an agent run hidden from the
    member: read for all the flow runs at once."""
    from oc8.collab.flow_context import HISTORY_KEY

    made_by: dict[tuple[uuid.UUID, str], set[uuid.UUID]] = {}
    for flow_run in flow_runs:
        context = flow_run.context or {}
        for states in (context.get("stages") or {}, context.get(HISTORY_KEY) or {}):
            for stage_id, state in states.items():
                made_by.setdefault((flow_run.id, stage_id), set()).update(named_runs(state))
    of_these = one_of(m.AgentBatch.flow_run_id, [flow_run.id for flow_run in flow_runs])
    marked = run_is_marked()
    agents = select(m.AgentBatch.agent_id).where(of_these)
    # The items' runs only where an agent of theirs read anything at all.
    if await db.scalar(
        select(m.AgentRun.id).where(marked, m.AgentRun.agent_id.in_(agents)).limit(1)
    ):
        items = runs_of_rows(m.AgentBatchRow.batch_id.in_(select(m.AgentBatch.id).where(of_these)))
        rows = await db.execute(
            select(m.AgentBatch.flow_run_id, m.AgentBatch.flow_stage_id, items.c.run_id)
            .join(items, items.c.batch_id == m.AgentBatch.id)
            .join(m.AgentRun, m.AgentRun.id == items.c.run_id)
            .where(marked)
        )
        for flow_run_id, stage_id, agent_run_id in rows:
            if flow_run_id is not None and stage_id is not None and agent_run_id is not None:
                made_by.setdefault((flow_run_id, stage_id), set()).add(agent_run_id)
    hidden = await hidden_among(db, set().union(*made_by.values()), member_id=member_id)
    withheld: dict[uuid.UUID, set[str]] = {}
    for (flow_run_id, stage_id), agent_runs in made_by.items():
        if agent_runs & hidden:
            withheld.setdefault(flow_run_id, set()).add(stage_id)
    return {run_id: frozenset(stages) for run_id, stages in withheld.items()}


async def flows_hidden(
    db: AsyncSession, flow_runs: Collection[m.FlowRun], *, member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those of the flow runs with a stage, or a start, hidden from the member:
    what one of its cards says may be from any of them."""
    if not flow_runs:
        return frozenset()
    started = await _starts_hidden(db, flow_runs, member_id=member_id)
    return started | frozenset(await stages_hidden(db, flow_runs, member_id=member_id))


async def tasks_hidden(
    db: AsyncSession, *where: ColumnElement[bool], member_id: uuid.UUID | None
) -> frozenset[uuid.UUID]:
    """Those of the tasks `where` admits with a run hidden from the member, and
    of the work one agent handed another that of a run nobody finds: its title is
    what the run before it said, and nobody can say any more what that had read."""
    marked = await _marked(db, m.AgentRun.task_id.in_(select(m.Task.id).where(*where)))
    hidden = await hidden_runs(db, marked, member_id=member_id)
    lost = await db.scalars(
        select(m.Task.id).where(
            *where,
            m.Task.parent_task_id.is_not(None),
            ~exists().where(m.AgentRun.task_id == m.Task.id),
        )
    )
    return frozenset(run.task_id for run in marked if run.id in hidden and run.task_id) | {*lost}


async def may_see_content(
    db: AsyncSession, run: m.AgentRun, *, member_id: uuid.UUID | None
) -> bool:
    """`hidden_runs` for one run."""
    return not await hidden_runs(db, [run], member_id=member_id)


async def may_see_file(
    db: AsyncSession, run: m.AgentRun, file: m.FileAttachment, *, member_id: uuid.UUID | None
) -> bool:
    """Whether the member may see a file `run` made: what the run read, as far
    as it says so yet, and what it had read when it kept the file."""
    kept = m.AgentRun(
        id=run.id,
        tenant_id=run.tenant_id,
        agent_id=run.agent_id,
        source=run.source,
        context=file.data_rights or {},
    )
    return await may_see_content(db, run, member_id=member_id) and await may_see_content(
        db, kept, member_id=member_id
    )


async def readable_runs(
    db: AsyncSession,
    *among: ColumnElement[bool],
    member_id: uuid.UUID | None,
    stored: ColumnElement[Any] | None = None,
) -> ColumnElement[bool]:
    """`hidden_runs` as a condition on `m.AgentRun`, for a query over the runs
    `among` admits, so that a limit is filled with visible ones. `stored`: the
    entries of rows joined to their run, instead of the run's."""
    if stored is None:
        stored = run_mark()
        # Whose run it is says the mark too.
        cols = run_columns(stored)
        entries = await distinct_entries(db, stored, run_is_marked(), *among)
    else:
        # A run that read nothing may still be joined to rows that hold something.
        mark = func.nullif(m.AgentRun.data_mark, NOTHING_READ)
        cols = run_columns(func.coalesce(mark, m.AgentRun.context, type_=JSONB))
        entries = await distinct_entries(db, stored, *among)
    if not entries:
        return true()
    looked = await sight(db, member_id=member_id, entries=entries)
    reviewed = select(m.Agent.id).where(in_review_sql())
    ways = [
        *looked.shown_sql(stored, m.AgentRun.agent_id.expression),
        and_(
            m.AgentRun.agent_id.in_(reviewed),
            holds_only(stored, looked.seen | shared(entries)),
        ),
    ]
    if member_id is not None:
        ways.append(
            and_(
                stored[UNASKED_KEY].astext.is_distinct_from("true"),
                is_conversation_of_sql(cols, member_id),
                *([holds_only(stored, entries - looked.closed)] if looked.closed else []),
            )
        )
    return or_(*ways)


async def board_rows_seen_by(
    db: AsyncSession, *among: ColumnElement[bool], member_id: uuid.UUID | None
) -> ColumnElement[bool]:
    """The condition on `m.DataBoardBatch` for the rows of those `among` admits
    that the member may see: like the content of the run that wrote them, for
    what it had read by then."""
    stored = m.DataBoardBatch.data_rights.expression
    entries = await distinct_entries(db, stored, *among)
    if not entries:
        return true()
    seen = await seen_entries(db, member_id=member_id, entries=entries)
    readable = await readable_runs(db, *among, member_id=member_id, stored=stored)
    of_run = select(m.AgentRun.id).where(m.AgentRun.id == m.DataBoardBatch.run_id, readable)
    # A run may be gone and its rows still there.
    return or_(holds_only(stored, seen), of_run.exists())


async def notes_seen_by(
    db: AsyncSession, store_id: uuid.UUID, *, agent: m.Agent, member_id: uuid.UUID
) -> ColumnElement[bool]:
    """The condition on `m.MemoryRecord` for the notes a person may read on the
    agent's memory page, like the content of its runs."""
    stored = m.MemoryRecord.record_metadata.expression
    entries = await distinct_entries(db, stored, m.MemoryRecord.store_id == store_id)
    if not entries:
        return true()
    seen = await seen_entries(db, member_id=member_id, entries=entries)
    if await agent_in_review(db, agent):
        seen |= shared(entries)
    return holds_only(stored, seen)


async def recallable(
    db: AsyncSession,
    stored: ColumnElement[Any],
    *among: ColumnElement[bool],
    agent: m.Agent,
    asker: Asker,
    colleagues_words: bool = False,
) -> ColumnElement[bool]:
    """The condition on rows with entries in `stored` for what `agent` may use
    for `asker`: what the gate would let them learn through it. Work nobody
    asked for, and an agent in review, use everything but what somebody's own
    login read, which is that member's alone. Of colleagues (`COLLEAGUES`) no
    agent, in review or not, tells anybody it does not know, unless what comes of
    it says that it holds `colleagues_words` and so is not told to them either."""
    entries = await distinct_entries(db, stored, *among)
    if not entries:
        return true()
    allowed: frozenset[str] = frozenset()
    if asker.kind == "person":
        allowed = await seen_entries(db, member_id=asker.member_id, entries=entries, agent=agent)
    if asker.kind == "automatic" or await agent_in_review(db, agent):
        allowed |= shared(entries)
    if asker.kind == "unidentified":
        allowed -= {COLLEAGUES}
    if colleagues_words:
        allowed |= {COLLEAGUES}
    return holds_only(stored, allowed)


def from_inside(*among: ColumnElement[bool]) -> ColumnElement[bool]:
    """The condition on `m.MemoryRecord` for the notes, of those `among` admits,
    that surely hold no words of somebody outside, among those without an entry,
    as one written before runs had `OUTSIDE_WORDS` says nothing of it: a person
    wrote it, or a run that shows it was started inside (`started_inside`). Not
    one whose run is gone, nor when a person only corrected it
    (`learning.proposals`)."""
    source = m.MemoryRecord.source_run_id
    runs = select(source).where(source.is_not(None), *among).correlate(None)
    by_person = and_(m.MemoryRecord.origin == "manual", source.is_(None))
    return and_(*among, or_(by_person, source.in_(started_inside(m.AgentRun.id.in_(runs)))))


async def _of_the_same_outsider(
    db: AsyncSession,
    run: m.AgentRun,
    files: ColumnElement[bool],
    *,
    agent: m.Agent,
    asker: Asker,
) -> ColumnElement[bool]:
    """Those of `files` that are of the request `run` works on (its own, its
    delegated runs' and those of the runs it goes on from), or of its messenger
    conversation. Of the first it may use what holds no more than it does, of
    the others only what holds no more than a message of theirs.

    The stages of the flow run it works in that are done are of the request too
    (R134), when the flow answers to somebody outside itself. An item of a table
    gets those, but no other item's. Where nobody is known to be outside (two
    colleagues wrote into one flow), the request is every stage and item of the
    flow and the runs behind a handoff."""
    from oc8.collab.flow_context import FLOW_ROOT_KEY

    context = m.AgentRun.context
    up = chain_up(m.AgentRun.id.in_(select(m.FileAttachment.owner_id).where(files)))
    request = [run]
    async for ancestor in causal_ancestors(db, run, through_decisions=True):
        request.append(ancestor)
    of_request = {part.id for part in request}
    of_flow: list[ColumnElement[bool]] = []
    if asker.outside:
        of_flow = [m.AgentRun.state == RunState.DONE.value]
        if any(part.source == BATCH_SOURCE for part in request):
            of_flow.append(m.AgentRun.source != BATCH_SOURCE)
    for part in request:
        runs, flows = await handed_to(db, part)
        if not asker.outside:
            of_request |= runs
        for flow_id in flows:
            flow_run = await db.get(m.FlowRun, flow_id)
            if flow_run is None or flow_run.tenant_id != run.tenant_id:
                continue
            if asker.outside and not (await flow_run_asker(db, flow_run)).outside:
                continue
            # Only what says so itself: start data may name any run.
            stages = m.AgentRun.id.in_(await flow_agent_runs(db, flow_run) - {None})
            in_flow = context[FLOW_ROOT_KEY].astext == str(flow_id)
            made_it = select(m.AgentRun.id).where(stages, in_flow, *of_flow)
            of_request |= set(await db.scalars(made_it))
    in_review = await agent_in_review(db, agent)

    async def holding(owners: Select[Any], known: Collection[str]) -> ColumnElement[bool]:
        of_these = m.AgentRun.id.in_(owners)
        may: set[str] = set(known)
        if in_review:
            may |= shared(await distinct_entries(db, run_mark(), run_is_marked(), of_these))
            of_file = m.FileAttachment.data_rights.expression
            may |= shared(
                await distinct_entries(db, of_file, files, m.FileAttachment.owner_id.in_(owners))
            )
            may -= {COLLEAGUES}
        runs = select(m.AgentRun.id).where(of_these, holds_only(run_mark(), may))
        return and_(
            m.FileAttachment.owner_id.in_(runs),
            holds_only(m.FileAttachment.data_rights.expression, may),
        )

    usable = [
        await holding(
            select(up.c.owner).where(up.c.at.in_(of_request)),
            await run_entries(db, [run.id]),
        )
    ]
    for told in request:
        ctx = told.context if isinstance(told.context, dict) else {}
        talk = ctx.get("conversation")
        if not isinstance(talk, dict) or not is_conversation_key(told.coalesce_key):
            continue
        message = {OUTSIDE_WORDS} | (
            await origin_mark(db, ctx.get(ORIGIN_KEY), told.agent_id)
        ).entries
        in_talk = (
            select(up.c.owner)
            .join(m.AgentRun, m.AgentRun.id == up.c.at)
            .where(
                m.AgentRun.coalesce_key.startswith(CONVERSATION_COALESCE_PREFIX, autoescape=True),
                context["conversation"] == cast(talk, JSONB),
            )
        )
        usable.append(await holding(in_talk, message))
    return or_(*usable)


async def usable_files(
    db: AsyncSession,
    *among: ColumnElement[bool],
    agent: m.Agent,
    asker: Asker,
    run: m.AgentRun | None = None,
) -> ColumnElement[bool]:
    """The condition on `m.FileAttachment` for those runs made, of the ones
    `among` admits, that `agent` may use for `asker`: `recallable` for what the
    run read and for what the file carries. Somebody outside gets only what is
    of the same request as `run` or of their own conversation, also while the
    agent is in review: they name any file of the organisation otherwise. So
    does whoever may be somebody outside (`may_be_outside`)."""
    files = and_(m.FileAttachment.owner_type == "agent_run", *among)
    if await may_be_outside(db, asker, run):
        if run is None:
            return false()
        return and_(files, await _of_the_same_outsider(db, run, files, agent=agent, asker=asker))
    of_file = await recallable(
        db, m.FileAttachment.data_rights.expression, files, agent=agent, asker=asker
    )
    made_by = m.AgentRun.id.in_(select(m.FileAttachment.owner_id).where(files))
    of_run = await recallable(db, run_mark(), made_by, agent=agent, asker=asker)
    return and_(
        files, of_file, m.FileAttachment.owner_id.in_(select(m.AgentRun.id).where(made_by, of_run))
    )


async def content_audience(db: AsyncSession, run_id: uuid.UUID) -> frozenset[uuid.UUID] | None:
    """The members a run's live content may reach, as `hidden_runs` decides for
    each. None: whoever sees the run."""
    row = (
        await db.execute(
            select(
                m.AgentRun.tenant_id,
                m.AgentRun.agent_id,
                m.AgentRun.source,
                run_mark().label("mark"),
            ).where(m.AgentRun.id == run_id, run_is_marked())
        )
    ).one_or_none()
    if row is None:
        return None
    # As stored now, never the session's object: its context may be a copy
    # somebody is still editing.
    run = m.AgentRun(
        id=run_id,
        tenant_id=row.tenant_id,
        agent_id=row.agent_id,
        source=row.source,
        context=row.mark,
    )
    if not of_systems(entries_of(run.context)):
        return None
    owners = {member_of(entry) for entry in entries_of(run.context)} - {None}
    if not owners and await agents_in_review(db, {run.agent_id}):
        return None
    members = list(
        await db.scalars(
            select(m.OrgMember).where(
                m.OrgMember.tenant_id == run.tenant_id,
                m.OrgMember.deleted_at.is_(None),
                *([m.OrgMember.id.in_(owners)] if owners else []),
            )
        )
    )
    teams = await seats_of_members(db, tenant_id=run.tenant_id, members=members)
    # Somebody of the same teams sees the same.
    answers: dict[tuple[uuid.UUID | None, frozenset[uuid.UUID]], bool] = {}
    audience: set[uuid.UUID] = set()
    for member in members:
        alike = (member.id if owners else None, teams[member.id])
        if alike not in answers:
            answers[alike] = not (await _withheld(db, [run], member_id=member.id))[0]
        if answers[alike]:
            audience.add(member.id)
    closed = await closed_entries(db, run.tenant_id, entries_of(run.context))
    if not is_unasked(run.context) and not closed:
        person = (await whose_run(db, run)).member_id
        audience |= {person} if person is not None else set()
    return frozenset(audience)
