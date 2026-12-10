"""`ModelRouter.embed_many`: several texts in order, admitted once, at most
`concurrency` provider calls at a time, cloud usage recorded once, and a
`timeout` that cancels the provider calls -- never the session's work."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from oc8.config import Settings
from oc8.modelrouter import EmbeddingUnavailable
from oc8.modelrouter.router import ModelRouter

pytestmark = pytest.mark.asyncio


def _local_router(monkeypatch: pytest.MonkeyPatch, delay: float = 0.01) -> dict[str, int]:
    seen = {"now": 0, "most": 0, "calls": 0}

    async def fake(self: ModelRouter, text: str, model: str) -> list[float]:
        seen["calls"] += 1
        seen["now"] += 1
        seen["most"] = max(seen["most"], seen["now"])
        try:
            await asyncio.sleep(delay)
        finally:
            seen["now"] -= 1
        return [float(len(text)), 0.0]

    monkeypatch.setattr(ModelRouter, "_embed_ollama", fake)
    return seen


async def test_local_texts_come_back_in_order_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _local_router(monkeypatch)
    router = ModelRouter(Settings())
    texts = ["x" * n for n in range(1, 31)]
    vectors = await router.embed_many(texts, model="nomic-embed-text", concurrency=4)
    assert vectors == [[float(n), 0.0] for n in range(1, 31)]
    assert seen["calls"] == 30 and seen["most"] == 4


async def test_a_timeout_cancels_the_calls_left(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _local_router(monkeypatch, delay=5)
    router = ModelRouter(Settings())
    with pytest.raises(EmbeddingUnavailable, match="took longer"):
        await router.embed_many(["a", "b"], model="nomic-embed-text", time_limit=0.05)
    assert seen["now"] == 0, "nothing keeps running"


async def test_no_texts_no_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _local_router(monkeypatch)
    assert await ModelRouter(Settings()).embed_many([]) == []
    assert seen["calls"] == 0


async def test_a_cloud_batch_is_admitted_once_and_metered_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = ModelRouter(Settings())
    admitted: list[str] = []
    recorded: list[int] = []

    async def admit(**kwargs: Any) -> tuple[str, str | None, str | None]:
        admitted.append(kwargs["label"])
        return "openai", "sk-test", None

    class _Adapter:
        async def embed_with_usage(self, text: str, model: str) -> tuple[list[float], int]:
            assert model == "text-embedding-3-small"
            return [float(len(text))], 3

    async def record(db: Any, *, tokens: int, **_: Any) -> None:
        recorded.append(tokens)

    monkeypatch.setattr(router, "_admit_cloud_embedding", admit)
    monkeypatch.setattr(router, "_adapter", lambda *a, **k: _Adapter())
    monkeypatch.setattr(router, "_record_embedding_usage", record)
    vectors = await router.embed_many(
        ["a", "bb", "ccc"],
        model="openai/text-embedding-3-small",
        tenant_id=uuid.uuid4(),
        db=object(),  # type: ignore[arg-type]
    )
    assert vectors == [[1.0], [2.0], [3.0]]
    assert admitted == ["openai/text-embedding-3-small"]
    assert recorded == [9], "one usage row for the batch"


async def test_a_cloud_call_without_reported_tokens_is_still_metered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As `embed` writes a row per call, a batch writes one whenever a call
    went through -- also when the provider reports no tokens."""
    router = ModelRouter(Settings())
    recorded: list[int] = []

    async def admit(**_: Any) -> tuple[str, str | None, str | None]:
        return "openai", "sk-test", None

    class _Adapter:
        async def embed_with_usage(self, text: str, model: str) -> tuple[list[float], int]:
            return [1.0], 0

    async def record(db: Any, *, tokens: int, **_: Any) -> None:
        recorded.append(tokens)

    monkeypatch.setattr(router, "_admit_cloud_embedding", admit)
    monkeypatch.setattr(router, "_adapter", lambda *a, **k: _Adapter())
    monkeypatch.setattr(router, "_record_embedding_usage", record)
    done: list[int] = []
    await router.embed_many(
        ["a", "b"],
        model="openai/text-embedding-3-small",
        tenant_id=uuid.uuid4(),
        db=object(),  # type: ignore[arg-type]
        on_done=lambda index, _vector: done.append(index),
    )
    assert recorded == [0]
    assert sorted(done) == [0, 1], "each finished text is reported"
