"""Fan out a dispatched inbound event to matching event-kind Trigger rows,
across every tenant -- mirrors the cron scheduler's tenant-discovery pattern
since RLS keeps each tenant's Trigger rows invisible outside its own bound
session. Registered once, as a single wildcard handler, at app startup."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import exists, select

from oc8 import models as m
from oc8.db.session import tenant_session
from oc8.events.types import InboundEvent
from oc8.tenants.activity import TenantInactive
from oc8.triggers.scheduler import fire_trigger, list_runnable_tenant_ids

logger = logging.getLogger(__name__)


def _what_happened(event: InboundEvent) -> dict[str, Any]:
    """A flow's event from this fan-out: which event it was, never its
    payload, which another organisation's trigger may have been sent."""
    return {"source": event.source, "type": event.type, "delivery_id": event.delivery_id}


def _key(event: InboundEvent, trigger: m.Trigger) -> str | None:
    """The fire's idempotency key: per trigger for an agent, per flow for a
    flow's trigger, so two triggers of one flow hearing the same delivery
    (through two of its agents) start it once. None without a delivery id."""
    if not event.delivery_id:
        return None
    if trigger.flow_id is not None:
        return f"{event.source}:{event.delivery_id}:flow:{trigger.flow_id}"
    return f"{event.source}:{event.delivery_id}:{trigger.id}"


async def handle_inbound_event(event: InboundEvent) -> None:
    """Each fire opens its own tenant_session -- see scheduler.run_scheduler_tick's
    docstring for why sharing one session across multiple fires is unsafe
    (fire_trigger()'s commit drops the transaction-local tenant binding)."""
    for tenant_id in await list_runnable_tenant_ids():
        try:
            async with tenant_session(tenant_id) as db:
                result = await db.execute(
                    select(m.Trigger.id).where(
                        m.Trigger.kind == "event",
                        m.Trigger.enabled.is_(True),
                        m.Trigger.event_source == event.source,
                        m.Trigger.event_type == event.type,
                        # A polled trigger fires only from its own login's
                        # poll (oc8.events.sources), never from a push.
                        m.Trigger.event_target_credential_id.is_(None),
                        m.Trigger.event_target_oauth_connection_id.is_(None),
                        # A flow's core event has no agent to start here.
                        m.Trigger.agent_id.is_not(None),
                        ~exists().where(m.EventSourceCursor.trigger_id == m.Trigger.id),
                    )
                )
                match_ids = list(result.scalars().all())
        except Exception:
            logger.exception("event handling failed to list matches for tenant %s", tenant_id)
            continue
        for trigger_id in match_ids:
            try:
                async with tenant_session(tenant_id) as db:
                    trigger = await db.get(m.Trigger, trigger_id)
                    if trigger is None:
                        continue
                    await fire_trigger(
                        db,
                        trigger,
                        tenant_id=tenant_id,
                        idempotency_key=_key(event, trigger),
                        # This fan-out is not bound to a tenant: every
                        # organisation with a matching trigger hears the same
                        # event, so its content is never handed on. A flow
                        # learns only what happened; an agent's task stays as
                        # it was.
                        payload=_what_happened(event) if trigger.flow_id is not None else None,
                        cause=event.cause,
                    )
            except TenantInactive:
                # The organisation stopped being allowed to run after it was
                # listed. Expected, not an error.
                logger.info(
                    "event handling skipped trigger %s: organisation %s is not active",
                    trigger_id,
                    tenant_id,
                )
            except Exception:
                logger.exception(
                    "event handling failed to fire trigger %s for tenant %s", trigger_id, tenant_id
                )
