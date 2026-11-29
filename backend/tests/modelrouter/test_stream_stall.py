"""The stall limit on a model stream (`OC8_MODEL_STREAM_STALL_SECONDS`).

A provider that accepts the request and then sends nothing was waited on for
the full HTTP timeout (three minutes). The limit gives such a stream up as a
retryable failure -- and must never cut one that is still sending.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from oc8 import models as m
from oc8.config import get_settings
from oc8.modelrouter.fallback import is_retryable, stream_completion_with_fallback
from oc8.modelrouter.router import ModelRouter
from oc8.modelrouter.streaming import (
    LOCAL_FIRST_CHUNK_FACTOR,
    StreamEndedEarly,
    StreamStalled,
    stream_with_fallback,
)
from oc8.modelrouter.types import (
    CompletionChunk,
    CompletionRequest,
    ModelParams,
    NeutralMessage,
    Usage,
)
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

#: Short enough to keep the suite fast, long enough to be told apart from the
#: gaps below on a busy machine.
LIMIT = 0.06


def _req(provider: str = "openai") -> CompletionRequest:
    return CompletionRequest(
        provider=provider,
        model="m",
        messages=[NeutralMessage(role="user", content="hi")],
        params=ModelParams(),
        api_key="sk-test",
    )


class _Scripted:
    """An adapter whose stream waits `gap` seconds before each chunk, and
    `tail` seconds after the last one before closing."""

    provider = "openai"

    def __init__(self, script: list[tuple[float, CompletionChunk]], *, tail: float = 0.0) -> None:
        self.script = script
        self.tail = tail
        self.closed = False

    async def complete(self, req: CompletionRequest) -> Any:  # pragma: no cover
        raise AssertionError("stream path must not call complete()")

    async def stream(self, req: CompletionRequest) -> AsyncIterator[CompletionChunk]:
        try:
            for gap, chunk in self.script:
                await asyncio.sleep(gap)
                yield chunk
            await asyncio.sleep(self.tail)
        finally:
            self.closed = True


async def _drain(adapter: Any, **kw: Any) -> list[CompletionChunk]:
    return [c async for c in stream_with_fallback(adapter, _req(), **kw)]


async def test_no_first_chunk_is_given_up_as_a_retryable_failure() -> None:
    adapter = _Scripted([(1.0, CompletionChunk(text="too late"))])
    with pytest.raises(StreamStalled) as info:
        await _drain(adapter, stall_seconds=LIMIT)
    assert isinstance(info.value, StreamEndedEarly)
    assert is_retryable(info.value)
    # The upstream connection is released, not left waiting.
    assert adapter.closed is True


async def test_reasoning_followed_by_silence_is_stalled() -> None:
    adapter = _Scripted(
        [(0.0, CompletionChunk(reasoning="The user asks")), (0.0, CompletionChunk(reasoning="."))],
        tail=1.0,
    )
    seen: list[str] = []
    with pytest.raises(StreamStalled):
        async for chunk in stream_with_fallback(adapter, _req(), stall_seconds=LIMIT):
            seen.append(chunk.reasoning)
    assert seen == ["The user asks", "."]
    assert adapter.closed is True


async def test_a_stream_that_keeps_sending_is_never_cut() -> None:
    """Far longer than the limit in total; no single gap reaches it."""
    script = [(LIMIT / 3, CompletionChunk(reasoning="r")) for _ in range(5)]
    script += [(LIMIT / 3, CompletionChunk(text="a")) for _ in range(5)]
    chunks = await _drain(_Scripted(script), stall_seconds=LIMIT)
    assert len(chunks) == 10
    assert "".join(c.text for c in chunks) == "aaaaa"


async def test_a_slow_reader_does_not_count_as_a_stall() -> None:
    """Only the wait for the provider is timed, not what the caller does with
    a chunk (writing it to a slow client, a database round trip)."""
    adapter = _Scripted([(0.0, CompletionChunk(text="a")), (0.0, CompletionChunk(text="b"))])
    texts: list[str] = []
    async for chunk in stream_with_fallback(adapter, _req(), stall_seconds=LIMIT):
        await asyncio.sleep(LIMIT * 2)
        texts.append(chunk.text)
    assert texts == ["a", "b"]


async def test_zero_switches_the_limit_off() -> None:
    adapter = _Scripted([(LIMIT * 2, CompletionChunk(text="slow but fine"))])
    chunks = await _drain(adapter, stall_seconds=0)
    assert chunks[0].text == "slow but fine"


async def test_a_local_model_gets_longer_for_its_first_chunk_only() -> None:
    """A local runtime loads the model into memory before the first token."""
    assert LOCAL_FIRST_CHUNK_FACTOR >= 2
    loading = _Scripted([(LIMIT * 1.5, CompletionChunk(text="loaded"))])
    chunks = await _drain(loading, stall_seconds=LIMIT, local=True)
    assert chunks[0].text == "loaded"

    # Once it answers, silence is silence.
    silent = _Scripted([(0.0, CompletionChunk(text="a")), (LIMIT * 3, CompletionChunk(text="b"))])
    with pytest.raises(StreamStalled):
        await _drain(silent, stall_seconds=LIMIT, local=True)

    # A cloud model gets no such allowance.
    with pytest.raises(StreamStalled):
        await _drain(_Scripted([(LIMIT * 1.5, CompletionChunk(text="late"))]), stall_seconds=LIMIT)


async def test_the_router_applies_the_configured_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "model_stream_stall_seconds", LIMIT)
    router = ModelRouter(settings)
    monkeypatch.setattr(
        router, "_adapter", lambda *a, **k: _Scripted([(1.0, CompletionChunk(text="late"))])
    )
    with pytest.raises(StreamStalled):
        _ = [c async for c in router.stream(_req())]

    monkeypatch.setattr(settings, "model_stream_stall_seconds", 0)
    monkeypatch.setattr(
        router,
        "_adapter",
        lambda *a, **k: _Scripted([(LIMIT * 2, CompletionChunk(text="ok", usage=Usage(1, 1)))]),
    )
    assert [c.text async for c in router.stream(_req())] == ["ok"]


async def test_the_default_is_45_seconds() -> None:
    from oc8.config import Settings

    assert Settings.model_fields["model_stream_stall_seconds"].default == 45


async def test_a_stalled_model_falls_over_to_the_next_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It reasoned and went silent: no answer went out, so the chain goes on."""
    tenant = uuid.uuid4()
    settings = get_settings()
    monkeypatch.setattr(settings, "model_stream_stall_seconds", LIMIT)
    async with app_session(tenant) as db:
        second = m.ModelConfig(tenant_id=tenant, provider="openai", model="gpt-4o-mini", params={})
        db.add(second)
        await db.flush()
        primary = m.ModelConfig(
            tenant_id=tenant,
            provider="openai",
            model="gpt-4o",
            params={},
            fallbacks=[str(second.id)],
        )
        db.add(primary)
        await db.flush()

        router = ModelRouter(settings)
        stalled = _Scripted([(0.0, CompletionChunk(reasoning="thinking"))], tail=1.0)
        good = _Scripted([(0.0, CompletionChunk(text="Antwort", usage=Usage(1, 1)))])
        adapters = iter([stalled, good])
        monkeypatch.setattr(router, "_adapter", lambda *a, **k: next(adapters))
        chunks = [
            c
            async for c in stream_completion_with_fallback(
                db,
                router,
                tenant_id=tenant,
                agent_id=uuid.uuid4(),
                primary=primary,
                no_config_provider="openai",
                no_config_model="gpt-4o",
                messages=[NeutralMessage(role="user", content="hi")],
                tools=[],
                params=ModelParams(),
                request_id=uuid.uuid4(),
                contains_restricted=False,
            )
        ]
    assert "".join(c.text for c in chunks) == "Antwort"
    assert stalled.closed is True
