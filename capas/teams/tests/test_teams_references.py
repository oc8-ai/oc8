"""The Redis store of conversation references (`events.source.RedisReferences`)
against a small fake of the Redis commands it uses: one client for the
process, a write only when a reference changed, and the longest unseen
references dropped past the cap."""

from __future__ import annotations

from collections.abc import Iterator
from types import ModuleType
from typing import Any

import pytest

from .conftest import FIELDS, ORG, activity, body, mention

pytestmark = pytest.mark.asyncio


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.writes: list[str] = []

    async def hdel(self, key: str, *fields: str) -> int:
        self.writes.append("hdel")
        held = self.hashes.get(key, {})
        return sum(held.pop(f, None) is not None for f in fields)

    async def zrem(self, key: str, *members: str) -> int:
        self.writes.append("zrem")
        held = self.zsets.get(key, {})
        return sum(held.pop(m, None) is not None for m in members)

    async def hmget(self, key: str, fields: list[str]) -> list[str | None]:
        held = self.hashes.get(key, {})
        return [held.get(f) for f in fields]

    async def zmscore(self, key: str, members: list[str]) -> list[float | None]:
        held = self.zsets.get(key, {})
        return [held.get(m) for m in members]

    async def hset(self, key: str, *, mapping: dict[str, str]) -> int:
        self.writes.append("hset")
        self.hashes.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self.writes.append("zadd")
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def expire(self, key: str, seconds: int) -> bool:
        self.writes.append("expire")
        return True

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zrange(self, key: str, start: int, stop: int) -> list[str]:
        ordered = sorted(self.zsets.get(key, {}).items(), key=lambda kv: (kv[1], kv[0]))
        return [m for m, _ in ordered[start : stop + 1]]

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))


@pytest.fixture
def redis_store(
    teams_source: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Any, FakeRedis, list[float]]]:
    fake = FakeRedis()
    made: list[int] = []
    now = [1_800_000_000.0]

    def connect(**_kwargs: Any) -> FakeRedis:
        made.append(1)
        return fake

    import redis.asyncio as redis

    monkeypatch.setattr(redis, "from_url", lambda *_a, **k: connect(**k))
    monkeypatch.setattr(teams_source, "clock", lambda: now[0])
    store = teams_source.RedisReferences()
    monkeypatch.setattr(teams_source, "references", store)
    yield store, fake, now
    assert len(made) <= 1, "one Redis client for the process"


def _channel(n: int) -> dict[str, Any]:
    return {"kind": "channel", "id": f"19:c{n}@thread.tacv2", "name": f"c{n}", "team_id": "t"}


async def test_a_reference_is_written_once_and_again_only_when_it_changed(
    redis_store: tuple[Any, FakeRedis, list[float]], teams_source: ModuleType
) -> None:
    store, fake, now = redis_store
    for _ in range(3):
        await teams_source.parse(body(activity(**mention())), dict(FIELDS), tenant_id=ORG)
    assert fake.writes.count("hset") == 1, "an unchanged reference is not written again"
    login = teams_source.login_key(FIELDS, ORG)
    names = sorted(r["id"] for r in await store.load(login))
    assert names == ["19:support@thread.tacv2", "19:teamgeneral@thread.tacv2"]

    renamed = activity(**mention())
    renamed["channelData"]["channel"]["name"] = "Help desk"
    await teams_source.parse(body(renamed), dict(FIELDS), tenant_id=ORG)
    assert fake.writes.count("hset") == 2
    # Unchanged for a day: only its last-seen time is written again.
    now[0] += teams_source.SEEN_REFRESH_SECONDS + 1
    await teams_source.parse(body(renamed), dict(FIELDS), tenant_id=ORG)
    assert fake.writes.count("hset") == 2
    assert fake.writes.count("zadd") == 3


async def test_a_direct_message_stores_no_reference(
    redis_store: tuple[Any, FakeRedis, list[float]], teams_source: ModuleType
) -> None:
    _store, fake, _now = redis_store
    await teams_source.parse(body(activity("personal", text="hi")), dict(FIELDS), tenant_id=ORG)
    assert fake.writes == []
    assert fake.hashes == {}


async def test_past_the_cap_the_longest_unseen_are_dropped(
    redis_store: tuple[Any, FakeRedis, list[float]],
    teams_source: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _fake, now = redis_store
    monkeypatch.setattr(teams_source, "MAX_REFERENCES", 3)
    for n in range(5):
        now[0] += 10
        await store.update("login", [_channel(n)], [])
    # c0 and c1 were dropped for c3 and c4; c0 comes back and pushes out c2.
    now[0] += 10
    await store.update("login", [_channel(0)], [])
    now[0] += teams_source.SEEN_REFRESH_SECONDS + 1
    await store.update("login", [_channel(0)], [])
    now[0] += 10
    await store.update("login", [_channel(5)], [])
    kept = sorted(r["name"] for r in await store.load("login"))
    assert kept == ["c0", "c4", "c5"]
    await store.update("login", [], ["channel:19:c4@thread.tacv2"])
    assert sorted(r["name"] for r in await store.load("login")) == ["c0", "c5"]
