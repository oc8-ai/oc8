"""Per-tenant event fan-out over Redis Pub/Sub. `publish_event` is best-effort:
a Redis failure is logged and swallowed so it never breaks a domain write."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Collection, Sequence
from typing import Any

import redis.asyncio as redis

from oc8.config import get_settings
from oc8.realtime.envelope import build_envelope

logger = logging.getLogger(__name__)


def channel_for(tenant_id: uuid.UUID) -> str:
    return f"oc8:events:{tenant_id}"


#: The key a control envelope starts with. Control envelopes travel on the
#: tenant channel so every replica's `ConnectionManager` hears them, and are
#: acted on there -- never forwarded to a browser.
CONTROL_KEY = "oc8_control"
#: Control: close every socket of `member_id` (they left the tenant).
CONTROL_MEMBER_GONE = "member_gone"


def control_envelope(kind: str, **fields: str) -> str:
    """A control message, serialised with `CONTROL_KEY` first so the manager
    recognises it before parsing anything else."""
    return json.dumps({CONTROL_KEY: kind, **fields})


class EventBus:
    def __init__(self, url: str) -> None:
        self._client: redis.Redis = redis.from_url(url, decode_responses=True)

    async def publish_event(
        self,
        tenant_id: uuid.UUID,
        type_: str,
        data: dict[str, Any],
        *,
        source: str,
        limit: Collection[uuid.UUID] | None = None,
    ) -> None:
        """`limit`: of the sockets that hear the event, only these members'."""
        env = build_envelope(tenant_id, type_, data, source, limit=limit)
        try:
            await self._client.publish(channel_for(tenant_id), json.dumps(env))
        except Exception:
            logger.warning(
                "event publish failed (type=%s tenant=%s)", type_, tenant_id, exc_info=True
            )

    async def publish_member_event(
        self,
        tenant_id: uuid.UUID,
        member_ids: Sequence[uuid.UUID],
        type_: str,
        data: dict[str, Any],
        *,
        source: str,
    ) -> None:
        """An event for named members only (spec §2.4). Same tenant channel --
        one subscriber per tenant stays the isolation unit -- but the envelope
        carries its audience and `ConnectionManager` delivers it to those
        members' sockets and nobody else's, feed sockets included."""
        if not member_ids:
            return
        env = build_envelope(tenant_id, type_, data, source, audience=member_ids)
        try:
            await self._client.publish(channel_for(tenant_id), json.dumps(env))
        except Exception:
            logger.warning(
                "member event publish failed (type=%s tenant=%s)", type_, tenant_id, exc_info=True
            )

    async def publish_member_gone(self, tenant_id: uuid.UUID, member_id: uuid.UUID) -> None:
        """Every replica closes `member_id`'s open sockets: a departed member
        must stop receiving anything, and `ws.py` checks `deleted_at` only at
        connect. Best-effort like every publish."""
        try:
            await self._client.publish(
                channel_for(tenant_id),
                control_envelope(CONTROL_MEMBER_GONE, member_id=str(member_id)),
            )
        except Exception:
            logger.warning(
                "member-gone publish failed (tenant=%s member=%s)",
                tenant_id,
                member_id,
                exc_info=True,
            )

    async def close(self) -> None:
        await self._client.aclose()


_bus: EventBus | None = None


def get_event_bus() -> EventBus:
    global _bus
    if _bus is None:
        _bus = EventBus(get_settings().redis_url)
    return _bus
