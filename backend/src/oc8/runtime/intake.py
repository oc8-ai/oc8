"""The only place an AgentRun is created and published. Owns dedup
(idempotency_key), coalescing (coalesce_key), and the commit-before-enqueue
ordering."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from oc8.batches.context import BATCH_KEY, BATCH_SOURCE, RESULT_KEY
from oc8.collab.flow_context import FLOW_SOURCE, FLOW_STAGE_KEY
from oc8.data_rights.asker import (
    ASKER_KEY,
    STAMPED_SOURCES,
    TEXT_AUTHORS_KEY,
    from_nobody_known,
)
from oc8.data_rights.conversation import ORIGIN_KEY, origin_mark
from oc8.data_rights.touched import OUTSIDE_WORDS, Mark, take_over
from oc8.models.run import AgentRun
from oc8.runtime.busy import has_started, is_conversation_key
from oc8.runtime.queue import get_run_queue
from oc8.runtime.repository import RunRepository
from oc8.runtime.run_context import append_event_messages, append_task_text
from oc8.runtime.states import RunState
from oc8.tenants.activity import TenantInactive, tenant_may_run


async def enqueue_run(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    agent_id: uuid.UUID,
    context: dict[str, Any],
    source: str,
    idempotency_key: str | None = None,
    coalesce_key: str | None = None,
    fold_running: bool = False,
    fold_text: str | None = None,
    task_id: uuid.UUID | None = None,
    agent_version_id: uuid.UUID | None = None,
    thing: uuid.UUID | None = None,
) -> tuple[AgentRun, bool]:
    """Create-and-publish a run, or reuse an existing one. The single intake
    point every run source funnels through.

    Returns (run, published). ``published=False`` means an existing run was
    reused -- deduped by ``idempotency_key`` or coalesced onto a still-queued
    run by ``coalesce_key`` -- and nothing new was put on the stream.

    ``task_id`` hands the run a task that already exists instead of letting the
    engine open one when it starts (see ``open_run_task``). Callers that create
    the task themselves -- an accepted handoff becoming work on a lead's desk --
    must pass it here rather than setting it afterwards: a worker can claim the
    run in between and open a second task for the same piece of work.

    ``agent_version_id`` pins the run to that version instead of the agent's
    current one -- a batch row runs the version its batch was frozen to.

    ``thing`` is the entry of the map a watch starts the run at
    (``world.watch.starting``). In ``context`` only a person's own start may name one.

    COMMITS ``db``. ``set_config('app.tenant_id', ..., is_local => true)`` is
    transaction-local, so the tenant binding ends at that commit: callers must
    not issue further queries on ``db`` afterwards. Already-loaded attributes on
    the returned run stay readable because the sessionmaker uses
    ``expire_on_commit=False``.

    Coalescing is a best-effort optimisation, not a correctness guarantee: two
    concurrent fires that both observe no queued row can each create a run.
    ``idempotency_key`` -- backed by a unique index -- is the correctness
    mechanism; coalescing only collapses the common case where a repeated fire
    lands while the prior run is still waiting to start.

    Coalescing is bypassed entirely whenever an ``idempotency_key`` is supplied,
    so the two mechanisms never compete: were coalescing allowed to run first it
    could match a still-queued sibling and return WITHOUT ever persisting the
    key, so a later redelivery of the same delivery would find no unique-index
    conflict and create a duplicate run. With a key present, the create-with-key
    path is the sole dedup and the key is always stored.

    ``fold_text`` is what this fire alone brings, already part of the task in
    ``context``: folded, it is added to the waiting run's task. It folds only
    where the run will still read it and answers to the same asker, whose mark
    (``data_rights.touched``) the run then has; anywhere else the fire gets a
    run of its own. So it does once the task would be longer than one tool
    result may be before a model gets only a preview of it
    (``SPILL_THRESHOLD_CHARS``): a run that fails on its length would take
    every call folded into it along.

    A fire from somebody nobody can name never folds: the run that answers one
    person would tell them what another wrote. Only a conversation says who it
    is with, by its key (``conversations.log.ConversationRef``).

    Raises ``TenantInactive`` for an organisation that may not run
    (``oc8.tenants.activity``), before any query: nothing is created, reused
    or committed, and ``db`` keeps whatever its caller had pending.
    """
    if not await tenant_may_run(tenant_id):
        raise TenantInactive(tenant_id)
    if source != "rehearsal":
        # A trigger's payload lands in the context: a `rehearsal` key there is
        # nobody's to set (only a test suite starts a rehearsal), so it is
        # dropped rather than carried -- inert anyway, as `is_rehearsal` reads
        # the run's source first.
        context = {k: v for k, v in context.items() if k != "rehearsal"}
    if source not in (BATCH_SOURCE, "rehearsal"):
        # Likewise the batch keys: only a batch starts a batch row's run (a
        # trial row's is a rehearsal), and a forged `batch` key would label a
        # trigger's run as a spreadsheet row and let it submit a row result.
        context = {k: v for k, v in context.items() if k not in (BATCH_KEY, RESULT_KEY)}
    if source not in (FLOW_SOURCE, BATCH_SOURCE, "rehearsal"):
        # Imported here: oc8.agent's package import loads the engine, which
        # reaches back into this module.
        from oc8.agent.result_request import RESULT_REQUEST_KEY

        # And the result request: only a flow stage or a batch row asks its run
        # for a structured result, and a forged one would withhold delegation
        # and hold the run back to submit values nobody reads. `flow_stage`
        # would tie the run's end to a flow it was never part of.
        context = {
            k: v for k, v in context.items() if k not in (RESULT_REQUEST_KEY, FLOW_STAGE_KEY)
        }
    if source != "manual":
        from oc8.world.given import THING_KEY

        # Which thing of the map a run is about, only a person's own start says, or core.
        context = {k: v for k, v in context.items() if k != THING_KEY}
        if thing is not None:
            context[THING_KEY] = str(thing)
    # Nobody has written into a run that does not exist yet.
    context = {k: v for k, v in context.items() if k != TEXT_AUTHORS_KEY}
    if source not in STAMPED_SOURCES:
        # Who asked, stamped where a run cannot show it otherwise: a forged
        # stamp would lend a person's data rights or lift the limit.
        context = {k: v for k, v in context.items() if k != ASKER_KEY}
    if source != "event":
        # Which message started the run: it may answer there without a release.
        context = {k: v for k, v in context.items() if k != ORIGIN_KEY}
    if source != "decision":
        from oc8.connections.causal import DECISION_OF_KEY

        # Which run asked for the decision: a person's own login is lent along it.
        context = {k: v for k, v in context.items() if k != DECISION_OF_KEY}
    # 1. Coalesce (best-effort): fold a repeat fire onto a still-queued run so
    #    it doesn't stack a second identical job. RLS scopes this to the tenant.
    #    Gate on ``idempotency_key is None``: coalescing only matches
    #    ``state='queued'`` and is best-effort, whereas idempotency_key is the
    #    exact-once mechanism. If a key is supplied, coalescing must NOT
    #    short-circuit ahead of the create-with-key path and drop the key --
    #    that would leave the key unpersisted and let a redelivery create a
    #    duplicate run. So skip coalescing entirely and let the savepoint +
    #    partial unique index be the sole dedup, guaranteeing the key is stored.
    conversation = is_conversation_key(coalesce_key)
    alone = idempotency_key is not None or (from_nobody_known(context) and not conversation)
    if coalesce_key is not None and not alone:
        # Imported here for the same reason as above.
        from oc8.agent.harness.stages.c_spill import SPILL_THRESHOLD_CHARS

        brings_words = conversation or fold_text is not None
        fold = (
            select(AgentRun)
            .where(
                AgentRun.agent_id == agent_id,
                AgentRun.coalesce_key == coalesce_key,
                # `fold_running` widens this to a run already working, and
                # only a CRON fire asks for it: a poll that fires while the
                # previous poll is still sweeping is the same instruction
                # twice, and starting a second container for it gave one
                # agent two containers reaching for the same ticket.
                #
                # An EVENT fire must NOT be folded that way. It fires because
                # something specific happened, and a run already past the
                # point where it would have noticed will never go back for
                # it -- the event would be silently dropped.
                AgentRun.state.in_(
                    [RunState.QUEUED.value, RunState.RUNNING.value]
                    if fold_running
                    else [RunState.QUEUED.value]
                ),
                # A conversation's message, or a call's text, folds only into
                # a run that has not started yet: one queued again after an
                # approval or an answer only finishes the call it was held on,
                # so it gets a run of its own (a message's held behind it,
                # `runtime.busy.holds_run`).
                *([~has_started(AgentRun.id)] if brings_words else []),
                *(
                    [
                        AgentRun.context[ASKER_KEY] == context.get(ASKER_KEY),
                        func.length(AgentRun.context["task"].astext) + len(f"\n\n{fold_text}")
                        <= SPILL_THRESHOLD_CHARS,
                    ]
                    if fold_text is not None
                    else []
                ),
            )
            .order_by(AgentRun.created_at.desc())
            .limit(1)
        )
        if brings_words:
            # A run an executor has claimed is locked for as long as its
            # claim lasts -- on the in-process runtime the whole run, with its
            # RUNNING state not yet committed, so it still reads as queued
            # and unstarted. Folded into, the words would be read by nobody
            # (the run's task and history were read at its start) and this
            # request would wait on the lock until the run ends. Skipped, they
            # get a run of their own (a message's held behind it, `holds_run`).
            fold = fold.with_for_update(of=AgentRun, skip_locked=True)
        existing = (await db.execute(fold)).scalar_one_or_none()
        if existing is not None:
            # A statement rather than `+= 1`, and it carries `updated_at`
            # forward unchanged: through the ORM, onupdate would stamp now()
            # on it, and a queued run's `updated_at` is the clock
            # `reconcile.recover_stranded_runs` reads. A cron folding onto its
            # own stranded run every minute would keep it looking fresh for
            # ever -- the trigger that wants the work done would be exactly
            # what stops it being recovered.
            count = (
                await db.execute(
                    update(AgentRun)
                    .where(AgentRun.id == existing.id)
                    .values(
                        coalesced_count=AgentRun.coalesced_count + 1,
                        updated_at=AgentRun.updated_at,
                    )
                    .returning(AgentRun.coalesced_count)
                    .execution_options(synchronize_session=False)
                )
            ).scalar_one()
            set_committed_value(existing, "coalesced_count", count)
            if conversation and isinstance(origin := context.get(ORIGIN_KEY), dict):
                await append_event_messages(db, existing, origin)
                # The run reads this message too, whatever it was queued with.
                mark = Mark(frozenset({OUTSIDE_WORDS})) | await origin_mark(
                    db, origin, existing.agent_id
                )
                await take_over(
                    db, existing, mark.entries, readers=mark.readers, unasked=mark.unasked
                )
            if fold_text is not None:
                await append_task_text(db, existing, fold_text)
            await db.commit()
            return existing, False

    # 2. Create inside a SAVEPOINT. If a concurrent intake already committed a
    #    run with this idempotency_key, the unique index raises IntegrityError;
    #    only the savepoint unwinds, leaving the outer transaction -- and its
    #    transaction-local tenant binding -- alive, so the follow-up SELECT is
    #    still RLS-scoped and can see the row that won the race.
    # `repo.create` pins the run to the agent's current version -- see its
    # docstring; every run-creation path gets that from the same funnel.
    repo = RunRepository(db)
    try:
        async with db.begin_nested():
            run = await repo.create(
                tenant_id=tenant_id,
                agent_id=agent_id,
                context=context,
                source=source,
                idempotency_key=idempotency_key,
                coalesce_key=coalesce_key,
                task_id=task_id,
                agent_version_id=agent_version_id,
            )
    except IntegrityError:
        existing = (
            await db.execute(select(AgentRun).where(AgentRun.idempotency_key == idempotency_key))
        ).scalar_one()
        await db.commit()
        return existing, False

    # 3. Commit, THEN publish -- never the other way round. The worker's
    #    XREADGROUP can return and load the run in its own session the instant
    #    the stream entry exists, so the row must be durably committed first.
    await db.commit()
    await get_run_queue().enqueue(run_id=run.id, tenant_id=tenant_id)
    return run, True


async def publish_run(*, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
    """Re-publish an already-persisted run onto the stream without creating a
    new one (e.g. the clarification path resuming a suspended run)."""
    await get_run_queue().enqueue(run_id=run_id, tenant_id=tenant_id)
