from __future__ import annotations

import asyncio
import json
import uuid

import pytest
import redis.asyncio as redis

from oc8.realtime.bus import EventBus, channel_for

pytestmark = pytest.mark.asyncio


async def test_publish_event_delivers_to_tenant_channel(redis_url: str) -> None:
    tenant_id = uuid.uuid4()
    bus = EventBus(redis_url)
    sub = redis.from_url(redis_url, decode_responses=True)
    pubsub = sub.pubsub()
    await pubsub.subscribe(channel_for(tenant_id))
    # drain the subscribe confirmation
    await pubsub.get_message(timeout=1.0)
    try:
        await bus.publish_event(
            tenant_id,
            "agent.status",
            {"agent_id": "a1", "status": "running"},
            source="oc8/agent/a1",
        )
        msg = None
        for _ in range(20):
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
            if msg is not None:
                break
        assert msg is not None, "no message received on the tenant channel"
        env = json.loads(msg["data"])
        assert env["type"] == "agent.status"
        assert env["tenantid"] == str(tenant_id)
        assert env["data"]["status"] == "running"
    finally:
        await pubsub.aclose()  # type: ignore[no-untyped-call]
        await sub.aclose()
        await bus.close()


async def test_publish_event_swallows_redis_failure() -> None:
    # A bus pointed at a dead port must not raise into the caller.
    bus = EventBus("redis://127.0.0.1:1/0")
    await bus.publish_event(uuid.uuid4(), "x", {}, source="s")  # must not raise
    await bus.close()


async def test_the_bus_never_pushes_for_an_approval(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`approval.created` on the bus is the realtime announcement only. Who is
    pushed to is decided where the approval is raised
    (`notifications.events.on_approval_created`), by who may decide it and by
    their settings -- a push from here would be a second one, and a tenant-wide
    one."""
    from oc8.notifications import push

    sent: list[str] = []

    async def _spy(*args: object, **kwargs: object) -> None:
        sent.append("push")

    monkeypatch.setattr(push, "send_push_for_tenant", _spy)
    monkeypatch.setattr(push, "send_push_to_members", _spy)
    tenant_id, approval_id, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    data = {"approval_id": str(approval_id), "title": "T", "detail": "D"}
    bus = EventBus(redis_url)
    try:
        await bus.publish_event(tenant_id, "approval.created", data, source="test")
        await bus.publish_member_event(tenant_id, [member], "approval.created", data, source="t")
        for _ in range(5):
            await asyncio.sleep(0)
    finally:
        await bus.close()
    assert sent == []
