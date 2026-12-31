"""Reconstruct a whole CompletionResult from a stream of chunks.

The engines (agent/engine.py, api/v1/internal_agent.py's /step) still need one
complete answer at the end of a turn -- department caching, tool-call salvage,
and budget metering all operate on the whole thing, not a chunk at a time.
Streaming only changes how that answer arrives: token by token, live, instead
of in one response. This module is the seam between the two: consume the
stream, publish each text fragment as it arrives (for the Live Log), and hand
back the same CompletionResult shape the rest of the run pipeline already
expects.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from oc8.modelrouter.streaming import StreamEndedEarly
from oc8.modelrouter.types import CompletionChunk, CompletionResult, ToolCall, Usage
from oc8.runtime.internal_text import AnswerGate, answer_only

OnText = Callable[[str], Awaitable[None]]


@dataclass
class StreamTiming:
    ttft_ms: int | None = None
    model_wait_ms: int = 0


@dataclass
class _PendingCall:
    id: str | None = None
    name: str | None = None
    arguments_json: str = ""


@dataclass
class _Accumulator:
    text_parts: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    replay_blocks: list[dict[str, Any]] = field(default_factory=list)
    calls: dict[int, _PendingCall] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = "stop"
    provider: str | None = None
    model: str | None = None
    reasoning_dropped: bool = False

    def absorb(self, chunk: CompletionChunk) -> None:
        if chunk.text:
            self.text_parts.append(chunk.text)
        if chunk.reasoning:
            self.reasoning_parts.append(chunk.reasoning)
        self.replay_blocks.extend(chunk.replay_blocks)
        if chunk.reasoning_dropped:
            self.reasoning_dropped = True
        for delta in chunk.tool_calls:
            call = self.calls.setdefault(delta.index, _PendingCall())
            if delta.id:
                call.id = delta.id
            if delta.name:
                call.name = delta.name
            call.arguments_json += delta.arguments_fragment
        # A provider reports usage once it knows the final count -- typically
        # only on the last chunk it sends, and always cumulative rather than
        # incremental, so the most recently reported value is the correct
        # total rather than something to sum across chunks.
        if chunk.usage is not None:
            self.usage = chunk.usage
        if chunk.stop_reason is not None:
            self.stop_reason = chunk.stop_reason
        if chunk.provider is not None:
            self.provider = chunk.provider
        if chunk.model is not None:
            self.model = chunk.model

    def result(self, *, is_answer: bool = True) -> CompletionResult:
        calls: list[ToolCall] = []
        truncated = False
        for index, call in sorted(self.calls.items()):
            raw = call.arguments_json.strip()
            if raw:
                try:
                    arguments = json.loads(raw)
                except ValueError:
                    # A call cut off by max_tokens ends mid-JSON. Executing it
                    # with half an argument list would act on arguments the
                    # model never wrote; drop it and let the runtimes' length
                    # retry ask again with a bigger budget instead.
                    truncated = True
                    continue
            else:
                # A call with no arguments streams zero input_json_delta/no
                # arguments fragment at all (e.g. a no-arg tool) -- treat an
                # empty accumulated string as "{}", not a parse error.
                arguments = {}
            calls.append(
                ToolCall(id=call.id or f"call_{index}", name=call.name or "", arguments=arguments)
            )
        reasoning = "".join(self.reasoning_parts).strip()
        text = "".join(self.text_parts)
        return CompletionResult(
            text=answer_only(text) if is_answer else text,
            tool_calls=calls,
            usage=self.usage,
            stop_reason=self.stop_reason,
            provider=self.provider or "",
            model=self.model or "",
            reasoning=reasoning or None,
            replay_blocks=self.replay_blocks,
            reasoning_dropped=self.reasoning_dropped,
            truncated_tool_calls=truncated,
        )


async def accumulate_stream(
    chunks: AsyncIterator[CompletionChunk],
    *,
    on_text: OnText | None = None,
    timing: StreamTiming | None = None,
    on_reasoning: OnText | None = None,
    is_answer: bool = True,
) -> CompletionResult:
    """Drain `chunks`, calling `on_text` with each text fragment (and
    `on_reasoning` with each reasoning fragment) as it arrives, and return the
    fully assembled CompletionResult once the stream ends. An answer ends where
    the model begins to copy oc8's own blocks (`runtime.internal_text`), in both. One
    that is no answer (`is_answer`), a summary for the model itself, stays whole."""
    started = time.monotonic() if timing is not None else None
    acc = _Accumulator()
    gate = AnswerGate()

    async def _show(text: str) -> None:
        if text and on_text is not None:
            await on_text(text)

    try:
        async for chunk in chunks:
            if timing is not None and timing.ttft_ms is None and chunk.text:
                timing.ttft_ms = int((time.monotonic() - started) * 1000)
            acc.absorb(chunk)
            await _show(gate.feed(chunk.text or ""))
            if chunk.reasoning and on_reasoning is not None:
                await on_reasoning(chunk.reasoning)
        await _show(gate.finish())
        return acc.result(is_answer=is_answer)
    except StreamEndedEarly as exc:
        # The call is abandoned, but what it sent is not nothing: tokens the
        # provider counted, and for a stall in mid-answer the text the person
        # has already read. A half-written tool call is dropped by result().
        await _show(gate.finish())
        exc.partial = acc.result(is_answer=is_answer)
        raise
    finally:
        if timing is not None:
            timing.model_wait_ms = int((time.monotonic() - started) * 1000)
