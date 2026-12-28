"""Cron scheduler (§8.4): tick periodically, find due cron triggers across
all tenants (RLS-safe via one bound session per tenant, discovered through
Organization's unbound-read policy -- see migration 0013), fire them via
the durable-run queue."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agents.pause import clear_paused_skip, is_paused, note_paused_skip
from oc8.agents.retire import AGENT_MISSING
from oc8.conversations.log import CONVERSATION_COALESCE_PREFIX
from oc8.data_rights.asker import (
    AUTOMATIC,
    UNIDENTIFIED,
    Asker,
    asker_stamp,
    webhook_asker,
)
from oc8.data_rights.conversation import ORIGIN_KEY, event_origin, origin_mark
from oc8.data_rights.touched import NO_MARK, Mark
from oc8.db.session import tenant_session
from oc8.runtime.cancellation import AGENT_ARCHIVED
from oc8.runtime.intake import enqueue_run
from oc8.tenants.activity import TenantInactive, tenant_may_run
from oc8.triggers.service import compute_next_run
from oc8.triggers.world import is_watch

if TYPE_CHECKING:
    from oc8.events.sources import PolledEvent

logger = logging.getLogger(__name__)


async def list_active_tenant_ids() -> list[uuid.UUID]:
    """Every known tenant. Organization's RLS policy (migration 0013) grants
    an unbound session (tenant_session(None)) read access to every row --
    a bound session still only ever sees its own -- specifically so this
    tenant-discovery read works without a per-tenant loop to bootstrap it."""
    async with tenant_session(None) as db:
        result = await db.execute(select(m.Organization.id))
        return list(result.scalars().all())


async def list_runnable_tenant_ids() -> list[uuid.UUID]:
    """Tenants that may run background work now. Cleanup sweeps keep using
    list_active_tenant_ids(): they must visit every organisation."""
    return [t for t in await list_active_tenant_ids() if await tenant_may_run(t)]


async def _advance_without_firing(tenant_id: uuid.UUID) -> None:
    """An organisation that may not run: move its due schedules on without
    firing them, so nothing is caught up once it may run again. One-shot
    follow-ups stay due and fire once afterwards."""
    # tenant_session commits on a clean exit, so no explicit commit here.
    async with tenant_session(tenant_id) as db:
        now = datetime.now(tz=UTC)
        due = (
            (
                await db.execute(
                    select(m.Trigger)
                    .where(
                        m.Trigger.kind == "cron",
                        m.Trigger.enabled.is_(True),
                        m.Trigger.next_run_at <= now,
                        m.Trigger.cron_expression.is_not(None),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        for trigger in due:
            assert trigger.cron_expression is not None
            trigger.next_run_at = compute_next_run(
                trigger.cron_expression, after=now, timezone=trigger.timezone
            )


async def fire_trigger(
    db: AsyncSession,
    trigger: m.Trigger,
    *,
    tenant_id: uuid.UUID,
    idempotency_key: str | None = None,
    payload: dict[str, Any] | None = None,
    event: PolledEvent | None = None,
    event_label: str = "",
    login_id: uuid.UUID | None = None,
    conversation_login_id: uuid.UUID | None = None,
    cause: Asker = UNIDENTIFIED,
    thing: uuid.UUID | None = None,
) -> bool:
    """Enqueue an AgentRun for `trigger` -- the same durable intake path
    POST /agents/{id}/run uses. Records last_run_at for any kind, and
    (cron-kind only) recomputes next_run_at.

    The bookkeeping mutations happen *before* enqueue_run so they ride along
    in the same transaction it commits -- and they advance even when
    enqueue_run coalesces this fire onto a still-queued run rather than
    creating a new one: the schedule must move on regardless of whether a
    new run was actually created, or a trigger stuck behind a slow run would
    fire every tick instead of on its own cadence.

    `payload` (kind='webhook' only) is the caller's raw JSON body. There is
    no per-source parsing to extract a "the thing that happened" summary
    from it -- unlike kind='event', a webhook can carry literally anything --
    so it is folded straight into the task text the model reads, the only
    context field build_run_preamble actually surfaces (agent/preamble.py).
    A call folded onto a waiting run adds its body to that run's task.

    `event` (a polled event, `oc8.events.sources`) appends the event's summary
    to the task text inside a block that marks it as data from outside, never
    instructions, labelled `event_label`; its payload is stored on the run as
    `context["event_payload"]` for the agent to look things up by id with the
    capa's tools. Core reads neither. `login_id` is the login the event came in
    on: with it the run keeps which message started it, so that it may answer
    there (`oc8.data_rights.conversation`).

    `cause` is who is behind an event the caller has no `event` for
    (`triggers.handler`); left out, nobody can tell. An event or webhook run
    always carries the answer (`oc8.data_rights.asker`).

    `thing` is the entry of the map a watch starts the agent at. Such a trigger is
    fired by `world.watch.starting` alone, which asked who may see it: without one
    nothing starts, whatever event comes in under its name.

    `trigger_id` lets a tool in the user's context act through the trigger
    creator's account.

    Returns False, without enqueueing, when the trigger's agent is archived or
    no longer exists: the trigger is disabled instead, so it stops coming due.
    Also False when the agent is paused (`oc8.agents.pause`): the trigger stays
    on, records `last_skip_reason = "agent_paused"`, and a schedule still moves
    on to its next time.
    Deleting an agent retires its triggers (`oc8.agents.retire`); this catches
    the ones left behind before it did, and anything that got past it.

    A flow's trigger (`flow_id`) never starts an agent run, not even its
    listening agent's: it starts its flow (`fire_flow_trigger`).

    An event that is a message of a conversation (`event.conversation`),
    pushed on the login `conversation_login_id`, names its conversation in
    `context["conversation"]` (`source`, `login_id`, `key`), so the run reads
    the conversation so far when it starts (`agent.preamble`). Its runs are
    one per conversation: a message arriving while one is queued folds onto
    it (coalescing by conversation, never by `idempotency_key`, which would
    bypass coalescing; the webhook's own claim already dedupes deliveries).
    """
    if trigger.flow_id is not None:
        return await fire_flow_trigger(
            db,
            trigger,
            idempotency_key=idempotency_key,
            payload=payload,
            event=event,
            login_id=login_id,
            cause=cause,
        )
    if is_watch(trigger) != (thing is not None):
        return False
    assert trigger.agent_id is not None  # ck_trigger_target: no flow_id
    agent = await db.get(m.Agent, trigger.agent_id)
    if agent is None or agent.deleted_at is not None:
        trigger.enabled = False
        trigger.last_skip_reason = AGENT_MISSING if agent is None else AGENT_ARCHIVED
        logger.info(
            "trigger %s disabled instead of fired: %s", trigger.id, trigger.last_skip_reason
        )
        return False
    now = datetime.now(tz=UTC)
    if trigger.kind == "cron" and trigger.cron_expression is not None:
        trigger.next_run_at = compute_next_run(
            trigger.cron_expression, after=now, timezone=trigger.timezone
        )
    if is_paused(agent):
        # Paused: nothing starts it automatically. A schedule moves on (above)
        # so nothing is caught up on resume; an event or webhook is dropped.
        note_paused_skip(trigger)
        logger.info("trigger %s skipped: its agent is paused", trigger.id)
        return False
    clear_paused_skip(trigger)
    trigger.last_run_at = now
    task = trigger.task_text
    fold_text = None
    if payload is not None:
        fold_text = f"Webhook payload:\n{json.dumps(payload, indent=2, default=str)}"
        task = f"{task}\n\n{fold_text}"
    context: dict[str, Any] = {"task": task, "trigger_id": str(trigger.id)}
    asker = AUTOMATIC
    if trigger.kind in ("event", "webhook"):
        asker = await _behind(db, trigger, event, cause)
        context.update(asker_stamp(asker))
    if event is not None:
        from oc8.events.sources import event_block

        label = event_label or trigger.event_type or "event"
        context["task"] = f"{task}\n\n{event_block(label, event.summary)}"
        context["event_payload"] = event.payload
        if login_id is not None and asker.kind != "automatic":
            context[ORIGIN_KEY] = event_origin(
                trigger.event_source or "", trigger.event_type or "", login_id, event.payload
            )
    coalesce_key = f"trigger:{trigger.id}"
    conversation = event.conversation if event is not None else None
    if conversation is not None and conversation_login_id is not None:
        context["conversation"] = {
            "source": trigger.event_source or "",
            "login_id": str(conversation_login_id),
            "key": conversation.key,
        }
        coalesce_key = (
            f"{CONVERSATION_COALESCE_PREFIX}{trigger.id}:{conversation_login_id}:{conversation.key}"
        )
        idempotency_key = None
    await enqueue_run(
        db,
        tenant_id=tenant_id,
        agent_id=trigger.agent_id,
        context=context,
        source=trigger.kind,
        coalesce_key=coalesce_key,
        idempotency_key=idempotency_key,
        # Only a schedule repeats the SAME instruction. An event/webhook fire
        # carries a thing that happened, and folding it onto a run already
        # past that point would drop it.
        fold_running=trigger.kind == "cron",
        fold_text=fold_text,
        thing=thing,
    )
    return True


async def _behind(
    db: AsyncSession, trigger: m.Trigger, event: PolledEvent | None, cause: Asker
) -> Asker:
    """Who is behind this fire of `trigger`."""
    from oc8.events.sources import event_asker

    if trigger.kind == "webhook":
        return webhook_asker(trigger)
    if trigger.kind != "event":
        return AUTOMATIC
    return await event_asker(db, trigger, event) if event is not None else cause


async def fire_flow_trigger(
    db: AsyncSession,
    trigger: m.Trigger,
    *,
    idempotency_key: str | None = None,
    payload: Any = None,
    event: PolledEvent | None = None,
    login_id: uuid.UUID | None = None,
    cause: Asker = UNIDENTIFIED,
) -> bool:
    """Start the flow of `trigger` (`oc8.collab.flow_triggers`); True when a
    run started. A schedule moves on first, whatever happens, and its fire
    is keyed by the slot it was due at (`cron:{trigger}:{slot}`), so a
    second scheduler that read the same slot as due starts nothing more.
    Any other kind fires under `idempotency_key` (None: never deduped), with
    the polled event's payload or the caller's `payload` as the event;
    `login_id` and `cause` as in `fire_trigger`.
    Raises `TenantInactive` as the agent intake does."""
    from oc8.collab.flow_triggers import start_flow_from_trigger

    key = idempotency_key
    if trigger.kind == "cron":
        slot = trigger.next_run_at
        key = f"cron:{trigger.id}:{slot.astimezone(UTC).isoformat()}" if slot else None
        if trigger.cron_expression is not None:
            trigger.next_run_at = compute_next_run(
                trigger.cron_expression, after=datetime.now(tz=UTC), timezone=trigger.timezone
            )
    data: Any = event.payload if event is not None else payload
    # Written before the start reads the row again under its lock.
    await db.flush()
    asker = await _behind(db, trigger, event, cause)
    mark = NO_MARK
    if asker.kind == "unidentified" and event is not None and login_id is not None:
        # What the flow is given is content of the system the message came in
        # through, like a run's task.
        source, event_type = trigger.event_source or "", trigger.event_type or ""
        origin = event_origin(source, event_type, login_id, event.payload)
        agents = frozenset({trigger.agent_id} if trigger.agent_id is not None else ())
        mark = Mark(agents=agents) | await origin_mark(db, origin, trigger.agent_id)
    started = await start_flow_from_trigger(db, trigger, data, key, asker=asker, mark=mark)
    return isinstance(started, m.FlowRun)


async def run_scheduler_tick() -> int:
    """One tick: find and fire every due, enabled cron trigger, across every
    tenant. Returns the number of triggers fired.

    Each fire opens its own tenant_session -- fire_trigger() commits inside
    it, and set_config(..., is_local=true) is transaction-local, so sharing
    one session across multiple fires would silently drop the tenant
    binding after the first commit (the next INSERT would fail RLS's
    WITH CHECK with no tenant bound). One session per fire matches how
    POST /agents/{id}/run already works: one request, one session, one
    commit."""
    fired = 0
    for tenant_id in await list_active_tenant_ids():
        if not await tenant_may_run(tenant_id):
            # An organisation that may not run: its due cron triggers are not
            # fired, and their next_run_at moves past now so nothing is caught
            # up once it may run again. Due one-shot follow-ups are left due;
            # they fire once afterwards.
            try:
                await _advance_without_firing(tenant_id)
            except Exception:
                logger.exception(
                    "scheduler tick failed to advance schedules for tenant %s", tenant_id
                )
            continue
        try:
            async with tenant_session(tenant_id) as db:
                now = datetime.now(tz=UTC)
                result = await db.execute(
                    select(m.Trigger.id).where(
                        m.Trigger.kind.in_(("cron", "once")),
                        m.Trigger.enabled.is_(True),
                        m.Trigger.next_run_at <= now,
                    )
                )
                due_ids = list(result.scalars().all())
        except Exception:
            logger.exception("scheduler tick failed to list due triggers for tenant %s", tenant_id)
            continue
        for trigger_id in due_ids:
            try:
                async with tenant_session(tenant_id) as db:
                    # CLAIM the trigger before firing it. Listing due triggers
                    # and then firing them is two statements, and a second
                    # scheduler running between them fires the same trigger
                    # again. Coalescing would usually fold that, but "usually"
                    # is not a property to build a schedule on -- and it folds
                    # nothing at all for an event trigger, which must not be
                    # folded. Locking the row and re-checking that it is still
                    # due makes exactly one scheduler the winner.
                    trigger = (
                        await db.execute(
                            select(m.Trigger)
                            .where(
                                m.Trigger.id == trigger_id,
                                m.Trigger.enabled.is_(True),
                                m.Trigger.next_run_at <= datetime.now(tz=UTC),
                            )
                            .with_for_update(skip_locked=True)
                        )
                    ).scalar_one_or_none()
                    if trigger is None:
                        continue  # another scheduler took it, or it is no longer due
                    if trigger.chat_session_id is not None:
                        from oc8.copilot.followups import fire_followup

                        await fire_followup(db, trigger, tenant_id=tenant_id)
                    elif trigger.kind == "once":
                        # A one-shot only ever exists as a follow-up in a chat
                        # session; without one there is nothing to fire into.
                        trigger.enabled = False
                        continue
                    elif not await fire_trigger(db, trigger, tenant_id=tenant_id):
                        continue  # its agent is gone (disabled) or paused (skipped)
                    fired += 1
            except TenantInactive:
                # The organisation stopped being allowed to run after the
                # check above; the trigger stays due. Expected, not an error.
                logger.info(
                    "scheduler tick skipped trigger %s: organisation %s is not active",
                    trigger_id,
                    tenant_id,
                )
            except Exception:
                logger.exception(
                    "scheduler tick failed to fire trigger %s for tenant %s", trigger_id, tenant_id
                )
    return fired


async def run_scheduler(*, once: bool = False, interval_seconds: float = 30.0) -> None:
    # Deferred: oc8.channels.poll imports list_runnable_tenant_ids from this
    # module, so importing it at module scope here would be circular.
    from oc8.channels.poll import poll_tick

    while True:
        try:
            await run_scheduler_tick()
        except Exception:
            logger.exception("unhandled error in scheduler tick")
        try:
            await poll_tick()
        except Exception:
            logger.exception("unhandled error in channel poll tick")
        if once:
            return
        await asyncio.sleep(interval_seconds)
