"""Streaming completions through the router.

The router was request/response only. A real agent harness streams, so the LLM
gateway (§8.7 R1) needs this path -- and it needs it without losing the two things
the control plane exists to do: report usage and stay provider-neutral.

Two rules encoded here:

- **Usage must be asked for.** An OpenAI-compatible upstream reports usage on a
  stream only when the request carries ``stream_options: {include_usage: true}``.
  Omitting it means every streamed call bills zero, which makes the §15.4 budget
  blind precisely for the traffic a self-driving runtime generates.
- **No provider may silently break.** An adapter without a ``stream`` method
  degrades to a single chunk holding the whole answer, rather than failing or
  being skipped.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol, runtime_checkable

import httpx

from oc8.modelrouter.http_errors import araise_for_status_with_body
from oc8.modelrouter.reasoning import (
    ThinkTagSplitter,
    cached_tokens_from,
    reasoning_field,
    reasoning_tokens_from,
)
from oc8.modelrouter.types import (
    CompletionChunk,
    CompletionRequest,
    CompletionResult,
    ToolCallDelta,
    Usage,
)

logger = logging.getLogger(__name__)

_DONE = "[DONE]"
# Rough characters-per-token, used ONLY when a provider reported no usage at all.
_CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    """A deliberately crude token estimate for output nothing reported.

    Exists so an unreported stream bills a non-zero number rather than nothing: a
    zero would hide a runaway agent from its budget, which is worse than being
    approximately right. Never use this when the provider did report usage.
    """
    if not text:
        return 0
    return max(1, len(text) // _CHARS_PER_TOKEN)


class StreamEndedEarly(RuntimeError):
    """The provider closed a stream that never finished: no answer text, no
    tool call, and none of the marks of a finished completion (a
    `finish_reason`, usage, `[DONE]`). Seen with a model that streamed some
    reasoning, went silent and closed the connection. It is a failed call,
    retryable like a dropped connection (`fallback.is_retryable`), never an
    empty answer."""

    #: What had arrived when the stream was given up, set by
    #: `accumulate_stream`: the usage the provider reported, if any, and for
    #: a `StreamStalled` after text the part of the answer that was written.
    partial: CompletionResult | None = None


class StreamStalled(StreamEndedEarly):
    """The provider sent nothing at all -- not even a keepalive -- for longer
    than the stall limit (`Settings.model_stream_stall_seconds`). Given up
    like a stream the provider closed itself, so the fallback chain takes
    over instead of the call waiting out the HTTP timeout.

    `after_text` tells the two cases apart that a caller must not treat
    alike: False, nothing of the answer was written yet and another model may
    answer; True, part of the answer is already in front of the person."""

    def __init__(self, message: str, *, after_text: bool = False) -> None:
        super().__init__(message)
        self.after_text = after_text


def heartbeat() -> CompletionChunk:
    """The marker an adapter yields for a line or event it does not forward
    (`CompletionChunk.heartbeat`)."""
    return CompletionChunk(heartbeat=True)


#: How many times the stall limit a stream's FIRST chunk may take. Between
#: chunks the plain limit applies to every stream.
#: A plain call: a request often queues at the provider before its first token.
FIRST_CHUNK_FACTOR = 2
#: A local runtime loads the model into memory first, and a call that asks the
#: model to reason may think without streaming anything (some reasoning models
#: send nothing until they are done). 180 s at the default of 45 -- the wait
#: every call had before the limit existed.
SLOW_START_FIRST_CHUNK_FACTOR = 4
_NO_EFFORT = frozenset({"", "off", "none"})


def asks_to_reason(req: CompletionRequest) -> bool:
    """Whether the call carries a reasoning level or an effort that is not
    switched off. `resolve_params` sets one for every model that can think and
    neither for one that cannot, so this also reads as "a thinking model"."""
    params = req.params
    if params.reasoning is not None:
        return True
    return params.effort is not None and params.effort.strip().lower() not in _NO_EFFORT


async def with_stall_limit(
    chunks: AsyncIterator[CompletionChunk],
    *,
    first_chunk_seconds: float,
    between_chunks_seconds: float,
    what: str,
) -> AsyncIterator[CompletionChunk]:
    """`chunks` without their heartbeat markers, given up with
    `StreamStalled` when the provider sends nothing for longer than the limit.

    Anything received restarts the clock -- content, usage, a heartbeat -- so
    a stream that keeps sending is never cut. The longer first-chunk limit
    lasts until the first chunk with text, reasoning or a tool call: an early
    usage report or a keepalive is no sign the model has started. Only the
    wait for the provider is timed, never what the reader does with a chunk.
    A limit of 0 or less times nothing; the markers are swallowed all the same.
    """
    it = chunks.__aiter__()
    limit = first_chunk_seconds
    after_text = False
    try:
        while True:
            timer = asyncio.timeout(limit if limit > 0 else None)
            try:
                async with timer:
                    chunk = await anext(it)
            except StopAsyncIteration:
                return
            except TimeoutError:
                # A TimeoutError of the adapter's own is not ours to rename.
                if not timer.expired():
                    raise
                raise StreamStalled(
                    f"{what} sent nothing for {limit:g} s; giving it up", after_text=after_text
                ) from None
            if chunk.heartbeat:
                continue
            if chunk.text or chunk.reasoning or chunk.tool_calls:
                limit = between_chunks_seconds
            after_text = after_text or bool(chunk.text)
            yield chunk
    finally:
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            await aclose()


@runtime_checkable
class SupportsStreaming(Protocol):
    async def stream(self, req: CompletionRequest) -> AsyncIterator[CompletionChunk]: ...


def _chunk_from_openai(data: dict[str, Any]) -> CompletionChunk | None:
    """One SSE payload -> a chunk, or None if it carries nothing we forward."""
    chunk = CompletionChunk()
    carries = False

    usage_raw = data.get("usage")
    if isinstance(usage_raw, dict):
        chunk.usage = Usage(
            tokens_in=int(usage_raw.get("prompt_tokens", 0) or 0),
            tokens_out=int(usage_raw.get("completion_tokens", 0) or 0),
            reasoning_tokens=reasoning_tokens_from(usage_raw, "completion_tokens_details"),
            cache_read_tokens=cached_tokens_from(usage_raw, "prompt_tokens_details"),
        )
        carries = True

    choices = data.get("choices") or []
    if choices:
        choice = choices[0]
        if choice.get("finish_reason"):
            chunk.stop_reason = str(choice["finish_reason"])
            carries = True
        delta = choice.get("delta") or {}
        if delta.get("content"):
            chunk.text = str(delta["content"])
            carries = True
        if reasoning := reasoning_field(delta):
            chunk.reasoning = reasoning
            carries = True
        for raw in delta.get("tool_calls") or []:
            fn = raw.get("function") or {}
            chunk.tool_calls.append(
                ToolCallDelta(
                    # Absent index means a single call: treat it as index 0 rather
                    # than dropping the fragment.
                    index=int(raw.get("index", 0) or 0),
                    id=raw.get("id"),
                    name=fn.get("name"),
                    arguments_fragment=str(fn.get("arguments") or ""),
                )
            )
            carries = True

    return chunk if carries else None


async def stream_openai_sse(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    client: httpx.AsyncClient | None = None,
) -> AsyncIterator[CompletionChunk]:
    """Stream an OpenAI-compatible chat completion as neutral chunks."""
    body = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    owned = client is None
    c = client or httpx.AsyncClient(timeout=180.0)
    # Inline <think> reasoning arrives inside `content`, possibly with a tag
    # split across two chunks; the splitter moves it to `reasoning`.
    think = ThinkTagSplitter()
    # What tells a finished completion from a dropped one (StreamEndedEarly).
    finished = False
    answered = False
    try:
        async with c.stream("POST", url, json=body, headers=headers) as resp:
            await araise_for_status_with_body(resp)
            async for line in resp.aiter_lines():
                line = line.strip()
                # A blank line only separates events.
                if not line:
                    continue
                # Comments (": keepalive") carry no payload, and neither does
                # any line skipped below -- but each shows the provider is
                # alive, which the stall limit needs to know (`heartbeat`).
                if not line.startswith("data:"):
                    yield heartbeat()
                    continue
                data_str = line[len("data:") :].strip()
                if data_str == _DONE:
                    finished = True
                    break
                try:
                    data = json.loads(data_str)
                except (ValueError, TypeError):
                    # A provider quirk must not cost the run; skip the line.
                    logger.debug("skipping unparseable stream line: %r", data_str[:120])
                    yield heartbeat()
                    continue
                chunk = _chunk_from_openai(data) if isinstance(data, dict) else None
                if chunk is None:
                    yield heartbeat()
                    continue
                finished = finished or bool(chunk.stop_reason) or chunk.usage is not None
                answered = answered or bool(chunk.text or chunk.tool_calls)
                if chunk.text:
                    chunk.text, inline = think.feed(chunk.text)
                    chunk.reasoning += inline
                yield chunk
        held_text, held_reasoning = think.flush()
        if held_text or held_reasoning:
            yield CompletionChunk(text=held_text, reasoning=held_reasoning)
        if not finished and not answered and not held_text:
            raise StreamEndedEarly(f"the stream from {url} closed before the model answered")
    finally:
        if owned:
            await c.aclose()


def chunk_from_result(result: CompletionResult) -> CompletionChunk:
    """A whole CompletionResult, reshaped as the one chunk a non-streaming
    caller would have produced -- shared by stream_with_fallback's own
    fallback path below and by test doubles that implement `.complete()`
    but not `.stream()`, so both stay a single true synthesis instead of
    two copies drifting apart."""
    return CompletionChunk(
        text=result.text,
        reasoning=result.reasoning or "",
        replay_blocks=list(result.replay_blocks),
        tool_calls=[
            ToolCallDelta(
                index=i,
                id=tc.id,
                name=tc.name,
                # Complete, not a fragment -- there is nothing to continue.
                arguments_fragment=json.dumps(tc.arguments),
            )
            for i, tc in enumerate(result.tool_calls)
        ],
        usage=result.usage,
        stop_reason=result.stop_reason,
        provider=result.provider,
        model=result.model,
    )


async def stream_with_fallback(
    adapter: Any, req: CompletionRequest, *, stall_seconds: float = 0, local: bool = False
) -> AsyncIterator[CompletionChunk]:
    """Stream from ``adapter``, or synthesise a single chunk if it cannot stream.

    The fallback keeps every provider usable through the gateway: a harness gets
    one chunk with the complete answer instead of an error.

    ``stall_seconds`` > 0 gives a silent stream up (`with_stall_limit`). The
    first chunk gets longer: four times the limit for a ``local`` runtime or a
    call that asks the model to reason, twice for any other. Here rather than
    in each adapter, so no provider -- a plugin's included -- is left out.
    The single-chunk fallback is one blocking call and is not timed.
    """
    stream = getattr(adapter, "stream", None)
    if callable(stream):
        slow_start = local or asks_to_reason(req)
        factor = SLOW_START_FIRST_CHUNK_FACTOR if slow_start else FIRST_CHUNK_FACTOR
        # Always, also with the limit off: this is where the adapters'
        # heartbeat markers end.
        async for chunk in with_stall_limit(
            stream(req),
            first_chunk_seconds=stall_seconds * factor,
            between_chunks_seconds=stall_seconds,
            what=f"the stream from {req.provider}/{req.model}",
        ):
            yield chunk
        return

    result: CompletionResult = await adapter.complete(req)
    yield chunk_from_result(result)
