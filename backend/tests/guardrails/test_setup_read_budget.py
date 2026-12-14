"""The setup-read budget (`setup_audit.take_setup_read`): one sliding window
per agent in Redis, shared by every API process, with the in-process window
as the fallback when Redis fails."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
import redis.asyncio as redis

from oc8.guardrails import setup_audit
from oc8.guardrails.setup_audit import SETUP_READS_PER_WINDOW, take_setup_read

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fresh_local_budget() -> Iterator[None]:
    setup_audit._setup_reads.clear()
    yield
    setup_audit._setup_reads.clear()


def _client(url: str) -> redis.Redis:
    return redis.from_url(url, decode_responses=True)


async def _keys(url: str, tenant_id: uuid.UUID) -> list[str]:
    client = _client(url)
    try:
        return [k async for k in client.scan_iter(match=f"oc8:setup_reads:{tenant_id}:*")]
    finally:
        await client.aclose()


async def test_two_processes_share_one_budget(redis_url: str) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    first = [
        await take_setup_read(tenant_id=tenant, agent_id=agent)
        for _ in range(SETUP_READS_PER_WINDOW // 2)
    ]
    # A second process: nothing of the first one's reads is in its memory.
    setup_audit._setup_reads.clear()
    second = [
        await take_setup_read(tenant_id=tenant, agent_id=agent)
        for _ in range(SETUP_READS_PER_WINDOW - SETUP_READS_PER_WINDOW // 2)
    ]
    setup_audit._setup_reads.clear()
    over = await take_setup_read(tenant_id=tenant, agent_id=agent)
    assert first + second == [None] * SETUP_READS_PER_WINDOW
    assert over is not None
    assert 1 <= over <= 60
    assert await _keys(redis_url, tenant) == [f"oc8:setup_reads:{tenant}:{agent}"]


async def test_concurrent_reads_never_slip_past_the_limit(redis_url: str) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    got = await asyncio.gather(
        *(
            take_setup_read(tenant_id=tenant, agent_id=agent)
            for _ in range(SETUP_READS_PER_WINDOW + 10)
        )
    )
    assert sum(1 for w in got if w is None) == SETUP_READS_PER_WINDOW


async def test_the_key_expires_with_the_window(redis_url: str) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None
    client = _client(redis_url)
    try:
        ttl = await client.pttl(f"oc8:setup_reads:{tenant}:{agent}")
    finally:
        await client.aclose()
    assert 0 < ttl <= setup_audit.SETUP_READ_WINDOW_S * 1000


async def test_expired_reads_free_the_budget(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 2)
    monkeypatch.setattr(setup_audit, "SETUP_READ_WINDOW_S", 0.3)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) == 1
    await asyncio.sleep(0.4)
    setup_audit._setup_reads.clear()
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None


async def test_agents_and_organisations_have_budgets_of_their_own(
    redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 1)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is not None
    assert await take_setup_read(tenant_id=tenant, agent_id=uuid.uuid4()) is None
    # The same agent id under another organisation's key is counted apart in
    # Redis; the in-process memory is cleared so only Redis decides.
    setup_audit._setup_reads.clear()
    assert await take_setup_read(tenant_id=uuid.uuid4(), agent_id=agent) is None


async def test_without_redis_the_local_window_still_limits(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _broken() -> redis.Redis:
        return redis.from_url(
            "redis://127.0.0.1:1/0", socket_timeout=0.5, socket_connect_timeout=0.5
        )

    monkeypatch.setattr(setup_audit, "_budget_client", _broken)
    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 2)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    with caplog.at_level("WARNING", logger=setup_audit.__name__):
        got = [await take_setup_read(tenant_id=tenant, agent_id=agent) for _ in range(3)]
    assert got[:2] == [None, None]
    assert got[2] is not None and 1 <= got[2] <= 60
    assert any("setup-read budget" in r.getMessage() for r in caplog.records)


async def test_a_redis_error_falls_back_to_the_local_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Failing:
        def register_script(self, _script: str) -> object:
            async def _run(**_k: object) -> object:
                raise redis.ResponseError("boom")

            return _run

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(setup_audit, "_budget_client", _Failing)
    monkeypatch.setattr(setup_audit, "SETUP_READS_PER_WINDOW", 1)
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is None
    assert await take_setup_read(tenant_id=tenant, agent_id=agent) is not None


async def test_removing_an_organisation_clears_its_budgets(redis_url: str) -> None:
    from oc8.tenants.removal import _clear_redis

    doomed, kept = uuid.uuid4(), uuid.uuid4()
    for _ in range(3):
        await take_setup_read(tenant_id=doomed, agent_id=uuid.uuid4())
    await take_setup_read(tenant_id=kept, agent_id=uuid.uuid4())
    assert len(await _keys(redis_url, doomed)) == 3

    await _clear_redis(doomed)

    assert await _keys(redis_url, doomed) == []
    assert len(await _keys(redis_url, kept)) == 1


async def test_the_budget_gives_up_on_redis_quickly(redis_url: str) -> None:
    # A hanging Redis must not hold a setup read for the shared client's 5 s:
    # the budget's own client waits half a second, then the fallback decides.
    client = setup_audit._budget_client()
    try:
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == 0.5
        assert kwargs["socket_connect_timeout"] == 0.5
    finally:
        await client.aclose()
    from oc8.runtime.job_record import _REDIS_TIMEOUT_S, redis_client

    shared = redis_client()
    try:
        assert shared.connection_pool.connection_kwargs["socket_timeout"] == _REDIS_TIMEOUT_S
    finally:
        await shared.aclose()
