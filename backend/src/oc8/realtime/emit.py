"""Thin helpers that both mutate domain state and publish the matching event,
so callers get one call instead of duplicated inline construction."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.ids import uuid_or_none
from oc8.realtime import audience
from oc8.realtime.bus import get_event_bus

logger = logging.getLogger(__name__)


async def publish_agent_status(agent: m.Agent) -> None:
    await get_event_bus().publish_event(
        agent.tenant_id,
        "agent.status",
        {"agent_id": str(agent.id), "status": agent.status},
        source=f"oc8/agent/{agent.id}",
    )


async def _binding(db: AsyncSession) -> str:
    """The tenant `db`'s transaction is bound to; "" for none. The binding is
    transaction-local (`tenant_session`), so a caller that committed mid-way
    (the isolated control plane publishes right after its commits) holds a
    session that would see nothing -- and, on some tables, raise."""
    return str(await db.scalar(text("SELECT current_setting('app.tenant_id', true)")) or "")


async def _bound_to(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Whether `db`'s transaction carries this tenant's RLS binding."""
    return await _binding(db) == str(tenant_id)


async def _look_up[T](
    db: AsyncSession | None,
    tenant_id: uuid.UUID,
    key: uuid.UUID,
    lookup: Callable[[AsyncSession, uuid.UUID], Awaitable[T]],
) -> T:
    """`lookup` for `key` on the caller's session while its transaction is open
    (it may hold the agent uncommitted: the in-process engine publishes inside
    its own transaction), bound again when a commit ended the binding: one
    request never takes a second connection while it holds one. Between two
    transactions, without a session, or on another tenant's, a fresh tenant
    session -- the same pattern as `EventBus._send_push` for the emitters that
    run with no session (the containerized runtimes' poll loops).

    In a savepoint, so that a failure leaves the caller's transaction usable;
    on the connection, as rolling back one of the session's would expire every
    object the caller holds."""
    if db is not None and db.in_transaction():
        async with (await db.connection()).begin_nested():
            bound = await _binding(db)
            if not bound:
                await db.execute(
                    text("SELECT set_config('app.tenant_id', :tid, true)"), {"tid": str(tenant_id)}
                )
            if bound in ("", str(tenant_id)):
                return await lookup(db, key)
    async with tenant_session(tenant_id) as fresh:
        return await lookup(fresh, key)


async def _audience_for(
    db: AsyncSession | None,
    tenant_id: uuid.UUID,
    key: uuid.UUID,
    lookup: Callable[[AsyncSession, uuid.UUID], Awaitable[audience.PersonalAudience]],
) -> audience.PersonalAudience:
    """`lookup` (`audience.personal_audience` of an agent, `audience.
    run_audience` of a run) for `key`, from the cache when it can, else as
    `_look_up` does. A lookup that fails publishes nothing."""
    hit = audience.cached(key)
    if hit is not None:
        return hit
    try:
        return await _look_up(db, tenant_id, key, lookup)
    except Exception:
        logger.warning(
            "could not resolve the live audience of %s; publishing nothing",
            key,
            exc_info=True,
        )
        return audience.UNKNOWN


async def _content_reach(
    db: AsyncSession | None, tenant_id: uuid.UUID, run_id: uuid.UUID | None
) -> frozenset[uuid.UUID] | None:
    """`audience.content_reach`, looked up as `_look_up` does and asked for
    every event: what the run read may have been noted by another process a
    moment ago. Nobody when the lookup fails. None: what the run read limits
    nobody."""
    if run_id is None:
        return None
    try:
        return await _look_up(db, tenant_id, run_id, audience.content_reach)
    except Exception:
        logger.warning("could not resolve who may see run %s", run_id, exc_info=True)
        return frozenset()


async def publish_run_content(
    db: AsyncSession | None,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    event: dict[str, Any],
    run_id: uuid.UUID | None = None,
) -> None:
    """The one door for what an agent's run SAYS (spec A4): `event` is
    `{"type", "data", "source"}`. A standard agent's goes tenant-wide as it
    always did; a personal agent's to its department's owner alone
    (`publish_member_event`); a personal agent's whose owner has left, or an
    agent the lookup cannot see, to nobody. What Oscar says in a chat goes to
    that chat's member alone (`copilot.privacy`), told by the event's `run_id`;
    without one, to nobody. Of all these only to who may see what the run read
    (`_content_reach`), which lets nobody hear more than without it; `run_id`
    names the run when the event does not. Status
    events are metadata (R2) and keep `publish_event`."""
    who = await _audience_for(db, tenant_id, agent_id, audience.personal_audience)
    if who.per_run:
        run_id = uuid_or_none(event["data"].get("run_id"))
        who = (
            await _audience_for(db, tenant_id, run_id, audience.run_audience)
            if run_id is not None
            else audience.UNKNOWN
        )
    type_, data, source = str(event["type"]), dict(event["data"]), str(event["source"])
    if who.personal and who.owner_member_id is None:
        return
    reach = await _content_reach(db, tenant_id, run_id or uuid_or_none(data.get("run_id")))
    bus = get_event_bus()
    if who.owner_member_id is not None:
        if reach is None or who.owner_member_id in reach:
            await bus.publish_member_event(
                tenant_id, [who.owner_member_id], type_, data, source=source
            )
    elif reach is None:
        await bus.publish_event(tenant_id, type_, data, source=source)
    elif reach:
        await bus.publish_event(tenant_id, type_, data, source=source, limit=reach)


async def publish_run_output_delta(
    tenant_id: uuid.UUID,
    *,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    chunk: str,
    db: AsyncSession | None = None,
) -> None:
    """One incremental slice of a run's live output (§8.1 containerized
    runtimes only): the newly-seen text `tail_new_lines()` just diffed out of
    a container's stdout, not the whole cumulative log. Deliberately carries
    no DB write of its own -- unlike `run.status` (persisted on `AgentRun`),
    this transcript exists only for a live viewer and is never replayed from
    a fresh page load, so there is nothing here to persist. Called straight
    from each containerized runtime's poll loop (opencode_runtime/codex_runtime/
    claude_code_runtime's runtime.py), which is why this takes tenant_id/run_id
    as plain values rather than a loaded row -- those plugins hold both already
    and a DB round-trip per poll tick would be wasted work.
    """
    if not chunk:
        return
    await publish_run_content(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event={
            "type": "run.output_delta",
            "data": {"run_id": str(run_id), "chunk": chunk},
            "source": f"oc8/run/{run_id}",
        },
    )


async def publish_copilot_changed(tenant_id: uuid.UUID, *, member_id: uuid.UUID, kind: str) -> None:
    """Ids only: the event bus is tenant-wide, so a colleague's browser receives
    this too -- it must say nothing but "something of member X changed"."""
    await get_event_bus().publish_event(
        tenant_id,
        f"copilot.{kind}",
        {"member_id": str(member_id)},
        source=f"oc8/copilot/{member_id}",
    )


async def publish_builder_changed(
    tenant_id: uuid.UUID,
    *,
    member_id: uuid.UUID,
    proposal_id: uuid.UUID,
    session_id: uuid.UUID | None,
) -> None:
    """A builder proposal's status changed (requested, applied, rejected).
    To the requester only, ids only; the card refetches. Callers publish it
    after their commit (`copilot.builder.announce_builder`)."""
    await get_event_bus().publish_member_event(
        tenant_id,
        [member_id],
        "copilot.agent_builder",
        {"proposal_id": str(proposal_id), "session_id": str(session_id) if session_id else None},
        source=f"oc8/copilot/builder/{proposal_id}",
    )


async def publish_solution_changed(
    tenant_id: uuid.UUID,
    *,
    member_id: uuid.UUID,
    proposal_id: uuid.UUID,
    session_id: uuid.UUID | None,
) -> None:
    """A solution proposal's status changed (applied, refused, superseded).
    To its owner only, ids only; the card refetches
    (`copilot.builder.announce_solution`)."""
    await get_event_bus().publish_member_event(
        tenant_id,
        [member_id],
        "copilot.solution",
        {"proposal_id": str(proposal_id), "session_id": str(session_id) if session_id else None},
        source=f"oc8/copilot/solution/{proposal_id}",
    )


async def publish_mcp_test_log(
    tenant_id: uuid.UUID, *, connection_id: uuid.UUID, step: str, message: str
) -> None:
    """One line of a "Test connection" run's progress (spawn/handshake/
    list_tools/result), for the connection's own log drawer. Deliberately
    carries no DB write of its own, same reasoning as `publish_run_output_delta`
    above: a fresh page load has nothing to lose by missing these, since the
    connection's persisted `health` field already carries the final verdict.
    `message` must already be operator-safe -- no secret values, only what
    `test_connection` itself would be willing to put in `health.error`.
    """
    await get_event_bus().publish_event(
        tenant_id,
        "mcp.test.log",
        {"connection_id": str(connection_id), "step": step, "message": message},
        source=f"oc8/mcp-connection/{connection_id}",
    )


async def publish_run_token_delta(
    tenant_id: uuid.UUID,
    *,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    text: str,
    db: AsyncSession | None = None,
    step: int | None = None,
) -> None:
    """One text fragment of a model turn as it streams in (Stage 2 token
    streaming), so the Live Log shows an answer forming word by word instead
    of appearing all at once when the turn finishes. Deliberately carries no
    DB write of its own, same as `publish_run_output_delta` above: it is the
    MODEL's own live text, not the container's raw stdout, but the reasoning
    is identical -- the full text still lands durably once the turn
    completes (the transcript entry engine.py/internal_agent.py already
    write), so a page loaded fresh mid-turn has nothing to lose by missing
    these fragments; only an already-open tab benefits from seeing them.

    `step` is the step the fragment belongs to: the text a model writes
    before a tool call and after it are two passages, which the tab sets
    apart instead of running them together.
    """
    if not text:
        return
    data: dict[str, Any] = {"run_id": str(run_id), "text": text}
    if step is not None:
        data["step"] = step
    await publish_run_content(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event={
            "type": "run.token_delta",
            "data": data,
            "source": f"oc8/run/{run_id}",
        },
    )


async def publish_run_reasoning_delta(
    tenant_id: uuid.UUID,
    *,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    step: int,
    text: str,
    db: AsyncSession | None = None,
) -> None:
    """One fragment of the model's reasoning as it streams in, for the step
    numbered `step`. The `run.token_delta` of reasoning, with the same
    no-DB-write rule: the step's reasoning lands durably on its `stepTimings`
    entry once the step finishes, so only an already-open tab needs these.
    """
    if not text:
        return
    await publish_run_content(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event={
            "type": "run.reasoning_delta",
            "data": {"run_id": str(run_id), "step": step, "text": text},
            "source": f"oc8/run/{run_id}",
        },
    )


async def publish_run_tool_call(
    tenant_id: uuid.UUID,
    *,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    call: dict[str, Any],
    db: AsyncSession | None = None,
) -> None:
    """One tool call the in-process engine just executed (§8.3), so an open
    Live Log tab appends it the instant it happens instead of only seeing
    the whole list once the run ends. Deliberately carries no DB write of
    its own -- unlike `run.output_delta` above, THIS data is already
    durable (the caller persists the same `call` dict via
    `oc8.runtime.run_context.append_tool_call` first), so a page loaded
    fresh mid-run still sees it; this only spares an already-open tab the
    wait for that reload.
    """
    await publish_run_content(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event={
            "type": "run.tool_call",
            "data": {"run_id": str(run_id), "call": call},
            "source": f"oc8/run/{run_id}",
        },
    )


async def publish_run_step_timing(
    tenant_id: uuid.UUID,
    *,
    run_id: uuid.UUID,
    agent_id: uuid.UUID,
    timing: dict[str, Any],
    db: AsyncSession | None = None,
) -> None:
    """One step's finished latency record (`oc8.agent.harness.step_timing`),
    so an open timeline tab fills in that step's duration the moment the next
    step starts instead of only once the whole run ends. Deliberately carries
    no DB write of its own, unlike `publish_run_tool_call` above:
    `stepTimings` has no incremental append path -- both runtimes' own step
    loops already hold this list (in memory for the in-process engine, on
    `run.context` for the isolated runtime) and it lands durably through the
    run's existing terminal/step-boundary context writes; this only spares an
    already-open tab the wait for that reload.
    """
    await publish_run_content(
        db,
        tenant_id=tenant_id,
        agent_id=agent_id,
        event={
            "type": "run.step_timing",
            "data": {"run_id": str(run_id), "timing": timing},
            "source": f"oc8/run/{run_id}",
        },
    )


#: `session.info` key: this session works for a run that writes no feed line.
_OFF_THE_FEED_KEY = "oc8_off_the_feed"


def keep_off_the_feed(db: AsyncSession) -> None:
    """Nothing `db` does from here writes to the activity feed: it works for a
    rehearsal (test run), whose only lasting traces are its run row, token
    usage and audit entries. Set by whoever loads such a run into a session."""
    db.info[_OFF_THE_FEED_KEY] = True


def _off_the_feed(db: AsyncSession) -> bool:
    return bool(db.info.get(_OFF_THE_FEED_KEY))


#: `session.info` key: the run this session works for.
_WORKS_FOR_KEY = "oc8_works_for_run"


def works_for_run(db: AsyncSession, run_id: uuid.UUID) -> None:
    """The feed lines `db` writes from here are the run's: whoever may not see
    what it read gets none of them. Set by whoever loads a run to carry it on."""
    db.info[_WORKS_FOR_KEY] = run_id


async def record_activity(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    status: str,
    message: str,
    detail: str | None = None,
    cache_hit: bool = False,
) -> m.ActivityEvent | None:
    """One feed line; None when `db` is kept off the feed (`keep_off_the_feed`)."""
    if _off_the_feed(db):
        return None
    run_id: uuid.UUID | None = db.info.get(_WORKS_FOR_KEY)
    row = m.ActivityEvent(
        tenant_id=tenant_id,
        agent_id=agent_id,
        run_id=run_id,
        status=status,
        message=message,
        detail=detail,
        cache_hit=cache_hit,
    )
    db.add(row)
    await db.flush()
    event: dict[str, Any] = {
        "type": "activity.logged",
        "data": {
            "id": str(row.id),
            "agent_id": str(agent_id) if agent_id else None,
            "status": status,
            "message": message,
            "detail": detail,
            "cacheHit": cache_hit,
        },
        "source": f"oc8/activity/{row.id}",
    }
    if agent_id is None:
        # No agent, nobody's personal content: the tenant's own line.
        await get_event_bus().publish_event(
            tenant_id, event["type"], event["data"], source=event["source"]
        )
    else:
        await publish_run_content(
            db, tenant_id=tenant_id, agent_id=agent_id, event=event, run_id=run_id
        )
    return row


async def note_focus(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID | None,
    task_id: uuid.UUID | None,
    focus: str,
    specific: bool = True,
    feed: bool = True,
    cache_hit: bool = False,
    record_url: str | None = None,
) -> None:
    """Record what an agent is working on right now: in the feed, and on the task.

    The feed answers "what happened", and only for whoever is watching. The task
    label answers "what is it doing" from the board, later and to anyone -- which
    is the whole difference for a SCHEDULED agent, whose card otherwise shows the
    trigger's text unchanged on every run: "check the ticket inbox", forever,
    with the ticket it is actually on visible nowhere.

    The label is cosmetic, so nothing here may cost a real action: a task that
    has gone missing is skipped, not raised.
    """
    if _off_the_feed(db):
        return
    # `feed=False` is for a refinement of something already logged -- the card
    # gains the record's name, the feed does not gain a duplicate line.
    if feed:
        await record_activity(
            db,
            tenant_id=tenant_id,
            agent_id=agent_id,
            status="info",
            message=focus,
            detail=record_url,
            cache_hit=cache_hit,
        )
    if task_id is None:
        return
    task = await db.get(m.Task, task_id)
    if task is None:
        return
    # Overwritten, not appended: the card answers "what now". A run walks several
    # records and only the current one is worth the two lines a card has.
    #
    # But a VAGUE focus never displaces a specific one. A run searches several
    # times -- for the stages, for the queue -- and any of those landing last used
    # to wipe the ticket it had actually worked: live, 20 of 32 cards read
    # "Durchsucht Ticket", identical on every one and useless. A search still
    # labels a task that has nothing yet, so a run that found an empty queue says
    # so rather than showing a blank card.
    if specific or not task.meta_label:
        task.meta_label = focus
    if record_url:
        payload = dict(task.payload or {})
        payload["record_url"] = record_url
        task.payload = payload
    await db.flush()


_AFTER_COMMIT_KEY = "oc8_after_commit"
#: Live references to the fire-and-forget publish tasks (an unreferenced task
#: can be garbage-collected mid-flight); self-pruning via the done callback.
_after_commit_tasks: set[asyncio.Task[None]] = set()


#: Per open SAVEPOINT, how many events were queued before it began: rolling the
#: savepoint back drops exactly the ones queued inside it.
_SAVEPOINT_MARKS_KEY = "oc8_after_commit_marks"


def _run_pending(session: Any) -> None:
    # `after_commit` fires for a released SAVEPOINT too; only the root
    # transaction's commit makes the rows visible to a reader.
    if session.in_nested_transaction():
        return
    session.info.pop(_SAVEPOINT_MARKS_KEY, None)
    pending = session.info.pop(_AFTER_COMMIT_KEY, [])
    for factory in pending:
        if isinstance(factory, _Call):
            try:
                factory.callback()
            except Exception:
                logger.warning("after-commit callback failed", exc_info=True)
            continue
        # Only a publish needs a running event loop; a callback sees to its own.
        task = asyncio.get_running_loop().create_task(factory())
        _after_commit_tasks.add(task)
        task.add_done_callback(_after_commit_tasks.discard)


def _drop_pending(session: Any, previous_transaction: Any) -> None:
    # `after_soft_rollback` fires for SAVEPOINT rollbacks too. The root
    # transaction's rollback means none of the rows ever existed; a savepoint's
    # means only the ones written inside it did not, so only the events queued
    # inside it go. A savepoint rolled back inside a transaction that then
    # commits keeps every event queued before it. A failed flush names its own
    # transaction, having rolled back the savepoint (or root) around it, which
    # may then end without another event.
    while not previous_transaction.nested and previous_transaction.parent is not None:
        previous_transaction = previous_transaction.parent
    if previous_transaction.parent is None:
        session.info.pop(_AFTER_COMMIT_KEY, None)
        session.info.pop(_SAVEPOINT_MARKS_KEY, None)
        return
    marks = session.info.get(_SAVEPOINT_MARKS_KEY, {})
    mark = marks.pop(previous_transaction, None)
    if mark is not None:
        del session.info.get(_AFTER_COMMIT_KEY, [])[mark:]


class _Call:
    """A plain callback queued with the after-commit publishes: called right
    in the root commit's `after_commit`, not started as a task."""

    __slots__ = ("callback",)

    def __init__(self, callback: Callable[[], None]) -> None:
        self.callback = callback


def publish_after_commit(db: AsyncSession, factory: Callable[[], Awaitable[None]]) -> None:
    """Publish only once the row the event names is visible to a reader.

    `chat.message_created` carries ids, and a browser refetches on it; published
    before the executor's commit, that refetch would come back without the
    message (the executor publishes run.status before it commits, see
    lib/live/apply-event.ts). Dropped on rollback: an event for a row that never
    existed is worse than none -- including one queued inside a SAVEPOINT that
    is rolled back while the transaction around it commits."""
    _queue_after_commit(db, factory)


def call_after_commit(db: AsyncSession, callback: Callable[[], None]) -> None:
    """Call `callback` once `db`'s ROOT transaction commits, with the same
    guarantees as `publish_after_commit`: a released SAVEPOINT does not fire
    it, a rollback (of the transaction, or of a savepoint it was queued in)
    drops it. Called synchronously inside the commit's `after_commit`, so it
    must be quick (start a background job, say); a raise is logged."""
    _queue_after_commit(db, _Call(callback))


def _queue_after_commit(db: AsyncSession, factory: Callable[[], Awaitable[None]] | _Call) -> None:
    sync = db.sync_session
    if not sa_event.contains(sync, "after_commit", _run_pending):
        sa_event.listen(sync, "after_commit", _run_pending)
        sa_event.listen(sync, "after_soft_rollback", _drop_pending)
    pending = sync.info.setdefault(_AFTER_COMMIT_KEY, [])
    # Mark every enclosing savepoint on the first event queued inside it. One
    # with no mark yet has had nothing queued inside it, so the current length
    # is exactly where its events begin.
    marks = sync.info.setdefault(_SAVEPOINT_MARKS_KEY, {})
    transaction = sync.get_nested_transaction()
    while transaction is not None and transaction.nested:
        marks.setdefault(transaction, len(pending))
        transaction = transaction.parent
    pending.append(factory)


async def publish_chat_message_created(
    db: AsyncSession,
    *,
    session: m.ChatSession,
    message: m.ChatMessage,
    run_id: uuid.UUID | None,
    acting_member_id: uuid.UUID | None = None,
    acting_role: str | None = None,
) -> None:
    """Spec §2.4: `{session_id, message_id, role, run_id}` to every member who
    can open the session -- and still reach its agent -- and to nobody else.
    The audience is resolved now, while the RLS tenant binding still holds;
    the publish waits for the commit."""
    from oc8.chat.audience import session_audience_or_nobody

    audience = await session_audience_or_nobody(
        db, session=session, acting_member_id=acting_member_id, acting_role=acting_role
    )
    if not audience:
        return
    tenant_id = session.tenant_id
    source = f"oc8/chat/{session.id}"
    data = {
        "session_id": str(session.id),
        "message_id": str(message.id),
        "role": message.role,
        "run_id": str(run_id) if run_id else None,
    }

    async def _publish() -> None:
        await get_event_bus().publish_member_event(
            tenant_id, audience, "chat.message_created", data, source=source
        )

    publish_after_commit(db, _publish)


def publish_chat_session_updated(
    db: AsyncSession, *, session: m.ChatSession, audience: Sequence[uuid.UUID]
) -> None:
    """`{session_id}` to `audience` once `db` commits: the chat's own fields
    (its title) changed, so its row in every list is refetched. Ids only, like
    `chat.message_created`; the audience is resolved by the caller while the
    RLS tenant binding still holds."""
    if not audience:
        return
    tenant_id = session.tenant_id
    members = list(audience)
    data = {"session_id": str(session.id)}
    source = f"oc8/chat/{session.id}"

    async def _publish() -> None:
        await get_event_bus().publish_member_event(
            tenant_id, members, "chat.session_updated", data, source=source
        )

    publish_after_commit(db, _publish)
