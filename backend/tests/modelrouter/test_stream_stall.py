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
    FIRST_CHUNK_FACTOR,
    SLOW_START_FIRST_CHUNK_FACTOR,
    StreamEndedEarly,
    StreamStalled,
    heartbeat,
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


async def test_a_plain_call_gets_twice_the_limit_for_its_first_chunk() -> None:
    """Queueing at a provider is common; a request that waits a little longer
    than the limit for its first token is not a dead one."""
    assert FIRST_CHUNK_FACTOR == 2
    queued = _Scripted([(LIMIT * 1.5, CompletionChunk(text="queued"))])
    assert (await _drain(queued, stall_seconds=LIMIT))[0].text == "queued"

    with pytest.raises(StreamStalled):
        await _drain(_Scripted([(LIMIT * 3, CompletionChunk(text="late"))]), stall_seconds=LIMIT)

    # Between chunks the plain limit applies.
    silent = _Scripted([(0.0, CompletionChunk(text="a")), (LIMIT * 1.5, CompletionChunk(text="b"))])
    with pytest.raises(StreamStalled):
        await _drain(silent, stall_seconds=LIMIT)


async def test_a_local_model_gets_four_times_the_limit_for_its_first_chunk() -> None:
    """A local runtime loads the model into memory before the first token."""
    assert SLOW_START_FIRST_CHUNK_FACTOR == 4
    loading = _Scripted([(LIMIT * 3, CompletionChunk(text="loaded"))])
    chunks = await _drain(loading, stall_seconds=LIMIT, local=True)
    assert chunks[0].text == "loaded"

    # Once it answers, silence is silence.
    silent = _Scripted([(0.0, CompletionChunk(text="a")), (LIMIT * 3, CompletionChunk(text="b"))])
    with pytest.raises(StreamStalled):
        await _drain(silent, stall_seconds=LIMIT, local=True)

    with pytest.raises(StreamStalled):
        await _drain(
            _Scripted([(LIMIT * 8, CompletionChunk(text="never"))]),
            stall_seconds=LIMIT,
            local=True,
        )


@pytest.mark.parametrize(
    "params",
    [
        ModelParams(reasoning="thorough"),
        ModelParams(reasoning="fast"),
        ModelParams(effort="high"),
        ModelParams(effort="minimal"),
    ],
)
async def test_a_call_that_asks_the_model_to_reason_gets_four_times_too(
    params: ModelParams,
) -> None:
    """Some models think without streaming anything; that is not silence."""
    req = _req()
    req.params = params
    thinking = _Scripted([(LIMIT * 3, CompletionChunk(text="thought it through"))])
    chunks = [c async for c in stream_with_fallback(thinking, req, stall_seconds=LIMIT)]
    assert chunks[0].text == "thought it through"

    # After the first chunk it is held to the plain limit like everyone.
    silent = _Scripted([(0.0, CompletionChunk(reasoning="r")), (LIMIT * 3, CompletionChunk())])
    with pytest.raises(StreamStalled):
        _ = [c async for c in stream_with_fallback(silent, req, stall_seconds=LIMIT)]


@pytest.mark.parametrize("effort", ["off", "none", "OFF", " ", ""])
async def test_reasoning_switched_off_is_a_plain_call(effort: str) -> None:
    req = _req()
    req.params = ModelParams(effort=effort)
    with pytest.raises(StreamStalled):
        _ = [
            c
            async for c in stream_with_fallback(
                _Scripted([(LIMIT * 3, CompletionChunk(text="late"))]), req, stall_seconds=LIMIT
            )
        ]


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


# --- activity is anything the provider sends, not only content (review I2/I3)


async def test_a_provider_that_only_sends_keepalives_is_alive() -> None:
    """A tool call buffered behind keepalives, a ping while the model thinks:
    the provider is working. The markers reset the clock and go no further."""
    script = [(LIMIT * 0.6, heartbeat()) for _ in range(8)]
    script.append((LIMIT * 0.6, CompletionChunk(text="here it is")))
    chunks = await _drain(_Scripted(script), stall_seconds=LIMIT)
    assert [c.text for c in chunks] == ["here it is"]
    assert not any(c.heartbeat for c in chunks)


async def test_keepalives_keep_a_stream_alive_between_chunks_too() -> None:
    script = [(0.0, CompletionChunk(text="a"))]
    script += [(LIMIT * 0.6, heartbeat()) for _ in range(4)]
    script.append((LIMIT * 0.6, CompletionChunk(text="b")))
    chunks = await _drain(_Scripted(script), stall_seconds=LIMIT)
    assert [c.text for c in chunks] == ["a", "b"]


async def test_keepalives_that_stop_do_not_save_a_dead_stream() -> None:
    adapter = _Scripted([(0.0, heartbeat()), (0.0, heartbeat())], tail=1.0)
    with pytest.raises(StreamStalled):
        await _drain(adapter, stall_seconds=LIMIT)
    assert adapter.closed is True


async def test_markers_never_reach_the_caller_even_with_the_limit_off() -> None:
    adapter = _Scripted([(0.0, heartbeat()), (0.0, CompletionChunk(text="a")), (0.0, heartbeat())])
    assert [c.text for c in await _drain(adapter, stall_seconds=0)] == ["a"]
    assert [c.text for c in await _drain(adapter)] == ["a"]


async def test_a_usage_only_chunk_does_not_end_the_first_chunk_allowance() -> None:
    """Anthropic reports the input tokens (`message_start`) within a second,
    long before a thinking model writes anything."""
    usage_first = [
        (0.0, CompletionChunk(usage=Usage(10, 0))),
        (LIMIT * 1.5, CompletionChunk(text="answer")),
    ]
    chunks = await _drain(_Scripted(usage_first), stall_seconds=LIMIT)
    assert [c.text for c in chunks] == ["", "answer"]

    req = _req()
    req.params = ModelParams(reasoning="thorough")
    thinking = _Scripted(
        [
            (0.0, CompletionChunk(usage=Usage(10, 0))),
            (0.0, heartbeat()),
            (LIMIT * 3, CompletionChunk(reasoning="so")),
            (LIMIT * 0.5, CompletionChunk(text="answer")),
        ]
    )
    chunks = [c async for c in stream_with_fallback(thinking, req, stall_seconds=LIMIT)]
    assert chunks[-1].text == "answer"

    # The allowance ends with the first content, for whoever had it.
    silent = _Scripted(
        [
            (0.0, CompletionChunk(usage=Usage(10, 0))),
            (0.0, CompletionChunk(reasoning="so")),
            (LIMIT * 1.5, CompletionChunk(text="late")),
        ]
    )
    with pytest.raises(StreamStalled):
        _ = [c async for c in stream_with_fallback(silent, req, stall_seconds=LIMIT)]


async def test_a_stall_says_whether_an_answer_had_started() -> None:
    with pytest.raises(StreamStalled) as before:
        await _drain(
            _Scripted([(0.0, CompletionChunk(reasoning="r"))], tail=1.0), stall_seconds=LIMIT
        )
    assert before.value.after_text is False
    with pytest.raises(StreamStalled) as after:
        await _drain(
            _Scripted([(0.0, CompletionChunk(text="Half"))], tail=1.0), stall_seconds=LIMIT
        )
    assert after.value.after_text is True


@pytest.mark.parametrize(("locality", "cut"), [("local", False), ("cloud", True)])
async def test_a_model_marked_local_gets_the_long_first_chunk_whatever_its_provider(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, locality: str, cut: bool
) -> None:
    """A local server behind the OpenAI-compatible provider loads its model
    like Ollama does; the model's own locality says so."""
    tenant = uuid.uuid4()
    settings = get_settings()
    monkeypatch.setattr(settings, "model_stream_stall_seconds", LIMIT)
    # Without a key the router would send an openai request to Ollama.
    monkeypatch.setattr(settings, "openai_api_key", "sk-test", raising=False)
    async with app_session(tenant) as db:
        primary = m.ModelConfig(
            tenant_id=tenant, provider="openai", model="served-here", locality=locality, params={}
        )
        db.add(primary)
        await db.flush()
        router = ModelRouter(settings)
        loading = _Scripted([(LIMIT * 3, CompletionChunk(text="loaded", usage=Usage(1, 1)))])
        monkeypatch.setattr(router, "_adapter", lambda *a, **k: loading)

        async def run() -> list[str]:
            return [
                c.text
                async for c in stream_completion_with_fallback(
                    db,
                    router,
                    tenant_id=tenant,
                    agent_id=uuid.uuid4(),
                    primary=primary,
                    no_config_provider="openai",
                    no_config_model="x",
                    messages=[NeutralMessage(role="user", content="hi")],
                    tools=[],
                    params=ModelParams(),
                    request_id=uuid.uuid4(),
                    contains_restricted=False,
                )
            ]

        if cut:
            with pytest.raises(StreamStalled):
                await run()
        else:
            assert await run() == ["loaded"]
