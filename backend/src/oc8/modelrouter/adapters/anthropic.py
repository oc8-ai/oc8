"""Anthropic adapter — Claude messages API with tool use."""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from oc8.modelrouter.http_errors import araise_for_status_with_body, raise_for_status_with_body
from oc8.modelrouter.levels import EFFORT_FOR_LEVEL
from oc8.modelrouter.reasoning_support import (
    anthropic_has_effort,
    anthropic_hides_thinking,
    anthropic_takes_temperature,
    anthropic_thinking_style,
)
from oc8.modelrouter.streaming import heartbeat
from oc8.modelrouter.types import (
    CompletionChunk,
    CompletionRequest,
    CompletionResult,
    ImagePart,
    NeutralMessage,
    ReasoningLevel,
    TextPart,
    ToolCall,
    ToolCallDelta,
    Usage,
    forced_tool,
)

logger = logging.getLogger(__name__)

_API_URL = "https://api.anthropic.com/v1/messages"
_VERSION = "2023-06-01"


def _content_blocks(content: str | list[Any]) -> list[dict[str, Any]] | str:
    if isinstance(content, str):
        return content
    blocks: list[dict[str, Any]] = []
    for part in content:
        if isinstance(part, TextPart):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ImagePart):
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": part.content_type,
                        "data": base64.b64encode(part.data).decode(),
                    },
                }
            )
    return blocks


#: Block types Anthropic requires back, unmodified, on the assistant turns of
#: an ongoing tool-use exchange when extended thinking is on.
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _current_exchange_start(messages: list[NeutralMessage]) -> int:
    """Index of the first message after the last plain user turn.

    Anthropic requires thinking blocks back only on the assistant turns of the
    tool-use exchange still in progress; earlier turns' reasoning is not sent
    (it would only be stripped again, at the caller's expense).
    """
    for index in range(len(messages) - 1, -1, -1):
        if messages[index].role == "user":
            return index + 1
    return 0


#: Anthropic allows four cache breakpoints per request; the top-level
#: `cache_control` takes one, so a request carries at most this many marked
#: messages. The last ones win: they cover the longest prefix.
_MAX_MARKED_MESSAGES = 3


def _marked_positions(messages: list[NeutralMessage]) -> set[int]:
    marked = [i for i, msg in enumerate(messages) if msg.cache_breakpoint and msg.content]
    return set(marked[-_MAX_MARKED_MESSAGES:])


def _with_cache_marker(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`content` as a block list whose last block carries the cache marker."""
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
    if blocks:
        blocks[-1] = {**blocks[-1], "cache_control": dict(_CACHE_CONTROL)}
    return blocks


def _to_anthropic_messages(
    messages: list[NeutralMessage], *, cache_markers: bool = False
) -> tuple[str | list[dict[str, Any]], list[dict[str, Any]]]:
    """`cache_markers`: honour `NeutralMessage.cache_breakpoint`. The system
    param is then a block list when one of its messages is marked (that block
    carries the marker); otherwise it stays the plain joined string."""
    system_parts: list[str] = []
    system_blocks: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []
    exchange_start = _current_exchange_start(messages)
    marked = _marked_positions(messages) if cache_markers else set()
    for position, msg in enumerate(messages):
        if msg.role == "system":
            # System messages never carry images in this design -- Anthropic's
            # system param is text-only.
            assert isinstance(msg.content, str)
            system_parts.append(msg.content)
            if not msg.content:
                # Anthropic rejects an empty text block (never marked either:
                # `_marked_positions` skips empty messages).
                continue
            block: dict[str, Any] = {"type": "text", "text": msg.content}
            if position in marked:
                block["cache_control"] = dict(_CACHE_CONTROL)
            system_blocks.append(block)
        elif msg.role == "user":
            content = _content_blocks(msg.content)
            if position in marked:
                content = _with_cache_marker(content)
            out.append({"role": "user", "content": content})
        elif msg.role == "assistant":
            blocks: list[dict[str, Any]] = []
            if position >= exchange_start and msg.tool_calls:
                # Signed blocks go first and verbatim, or the API rejects the
                # tool result that follows.
                blocks.extend(
                    block
                    for block in msg.replay_blocks
                    if block.get("type") in _THINKING_BLOCK_TYPES
                )
            if msg.content:
                content_blocks = _content_blocks(msg.content)
                if position in marked:
                    content_blocks = _with_cache_marker(content_blocks)
                if isinstance(content_blocks, str):
                    blocks.append({"type": "text", "text": content_blocks})
                else:
                    blocks.extend(content_blocks)
            for tc in msg.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments}
                )
            out.append({"role": "assistant", "content": blocks})
        elif msg.role == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": msg.tool_call_id or "",
                            "content": msg.content,
                        }
                    ],
                }
            )
    if any("cache_control" in block for block in system_blocks):
        return system_blocks, out
    return "\n".join(system_parts), out


#: Keys this adapter always sets itself. An operator-supplied `extra` key
#: matching one of these is dropped rather than applied -- see _build_payload.
#: `effort` is here although the adapter never sends it: Anthropic takes effort
#: only inside `output_config`, and a stray top-level copy would 400.
#: `cache_control` belongs to the OC8_ANTHROPIC_PROMPT_CACHING switch: a
#: per-model override (a 1h TTL, say) would make the cost of a step depend on
#: a raw parameter nobody sees on the costs page.
_RESERVED_PAYLOAD_KEYS = frozenset(
    {
        "model",
        "max_tokens",
        "messages",
        "temperature",
        "effort",
        "system",
        "tools",
        "stream",
        "cache_control",
    }
)

#: Fields oc8 itself stamps into `extra` for OpenAI-shaped providers. Anthropic
#: refuses any unknown top-level field with a 400 ("Extra inputs are not
#: permitted"), so one of these would fail every Claude request. Claude caches
#: through `cache_control` (above) instead of `prompt_cache_key`.
_OPENAI_ONLY_EXTRA_KEYS = frozenset({"prompt_cache_key"})

#: Top-level, so Anthropic puts the breakpoint on the last cacheable block
#: itself: the next step of the same run reads everything up to there at a
#: tenth of the price instead of paying for the whole transcript again.
_CACHE_CONTROL = {"type": "ephemeral"}

#: `budget_tokens` per level for models that think on a budget (Claude 3.7 to
#: 4.5). The API takes >= 1024 and < max_tokens; fast forces no thinking.
_THINKING_BUDGET: dict[ReasoningLevel, int] = {"balanced": 4096, "thorough": 16384}
_MIN_THINKING_BUDGET = 1024


def _thinking_config(model: str, level: ReasoningLevel, max_tokens: int) -> dict[str, Any] | None:
    """The `thinking` block for `level`, or None to leave thinking alone.

    Fast forces nothing: the lowest effort is the whole ask. Balanced and
    thorough turn thinking on, since Claude 4.6 to 4.8 and every budget model
    run without it otherwise.
    """
    if level == "fast":
        return None
    style = anthropic_thinking_style(model)
    if style == "adaptive":
        config: dict[str, Any] = {"type": "adaptive"}
        if anthropic_hides_thinking(model):
            config["display"] = "summarized"
        return config
    if style == "budget":
        # Half the room at most, so the answer itself still fits.
        budget = min(_THINKING_BUDGET[level], max_tokens // 2)
        if budget < _MIN_THINKING_BUDGET:
            return None
        return {"type": "enabled", "budget_tokens": budget}
    return None


def _reasoning_fields(req: CompletionRequest) -> tuple[str | None, dict[str, Any] | None]:
    """(`output_config.effort`, `thinking`) for this request (spec 2026-11-11 §6).

    A level maps to low/medium/high and, above fast, to thinking. Without a
    level, a configured free-form effort goes through verbatim. A model that
    takes no effort gets none either way.
    """
    level = req.params.reasoning
    if level is not None:
        effort = EFFORT_FOR_LEVEL[level] if anthropic_has_effort(req.model) else None
        return effort, _thinking_config(req.model, level, req.params.max_tokens)
    if req.params.effort and anthropic_has_effort(req.model):
        return req.params.effort, None
    return None, None


def _build_payload(
    req: CompletionRequest, *, include_temperature: bool = True, prompt_caching: bool = False
) -> dict[str, Any]:
    system, messages = _to_anthropic_messages(req.messages, cache_markers=prompt_caching)
    payload: dict[str, Any] = {
        "model": req.model,
        "max_tokens": req.params.max_tokens,
        "messages": messages,
    }
    if prompt_caching:
        payload["cache_control"] = dict(_CACHE_CONTROL)
    effort, thinking = _reasoning_fields(req)
    if effort is not None:
        payload["output_config"] = {"effort": effort}
    if thinking is not None:
        payload["thinking"] = thinking
    if system:
        payload["system"] = system
    if req.tools:
        payload["tools"] = [
            {"name": t.name, "description": t.description, "input_schema": t.parameters}
            for t in req.tools
        ]
    # Applied last so an operator-typed key can never clobber a field this
    # adapter relies on -- see ModelParams.extra.
    for key, value in (req.params.extra or {}).items():
        if key in _RESERVED_PAYLOAD_KEYS or key in _OPENAI_ONLY_EXTRA_KEYS:
            continue
        if key == "thinking" and thinking is not None:
            continue
        if key == "output_config" and effort is not None:
            # Other keys (a response `format`) still apply; the effort set
            # from the level or the configured value wins.
            if isinstance(value, dict):
                payload["output_config"] = {**value, "effort": effort}
            continue
        payload[key] = value
    # Sampling parameters are incompatible with thinking, whether the level or
    # an operator's `extra` turned it on, and Claude from Opus 4.7 on refuses
    # them outright.
    if include_temperature and "thinking" not in payload and anthropic_takes_temperature(req.model):
        payload["temperature"] = req.params.temperature
    # A forced tool: Anthropic refuses one next to extended thinking, so
    # there the model is left to call it by itself (the prompt asks it to).
    forced = forced_tool(req)
    if forced is not None and "thinking" not in payload:
        payload["tool_choice"] = {"type": "tool", "name": forced}
    return payload


#: The one stop reason the runtimes act on by name: an answer cut off by the
#: budget. Every other provider reports it as "length", and the retry with a
#: bigger budget (engine.py, internal_agent.py) looks for exactly that; an
#: always-thinking Claude can spend the whole budget before it writes a word.
_STOP_REASONS = {"max_tokens": "length"}


def _stop_reason(raw: object) -> str:
    """Anthropic's `stop_reason` in the router's words. "refusal" and the
    others pass through for the runtimes to read."""
    return _STOP_REASONS.get(str(raw), str(raw))


# Live, 2026-09: newer Claude models (claude-sonnet-5, claude-opus-5, ...)
# reject `temperature` outright rather than merely ignoring it.
# `anthropic_takes_temperature` leaves it out for the versions known to, but
# a name it cannot read (a gateway alias) or a rule that has gone stale still
# ends here: any 400 whose message names `temperature` is retried once
# without the field, whatever the wording ("is deprecated for this model",
# "may only be set to 1").
_TEMPERATURE_DEPRECATED = re.compile(r'"message"\s*:\s*"[^"]*temperature', re.IGNORECASE)


def _is_temperature_deprecated(exc: httpx.HTTPStatusError) -> bool:
    return exc.response.status_code == 400 and bool(_TEMPERATURE_DEPRECATED.search(str(exc)))


def _input_usage(raw: dict[str, Any]) -> Usage:
    """The prompt side of Anthropic's `usage`. With caching, `input_tokens`
    counts only the uncached tail; the whole prompt is that plus what was
    written to and read from the cache."""
    uncached = int(raw.get("input_tokens", 0) or 0)
    written = int(raw.get("cache_creation_input_tokens", 0) or 0)
    read = int(raw.get("cache_read_input_tokens", 0) or 0)
    return Usage(
        tokens_in=uncached + written + read,
        cache_read_tokens=read,
        cache_write_tokens=written,
    )


class AnthropicAdapter:
    provider = "anthropic"

    def __init__(self, api_key: str, *, prompt_caching: bool = True) -> None:
        self._api_key = api_key
        self._prompt_caching = prompt_caching

    def _payload(
        self, req: CompletionRequest, *, include_temperature: bool = True
    ) -> dict[str, Any]:
        return _build_payload(
            req, include_temperature=include_temperature, prompt_caching=self._prompt_caching
        )

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": _VERSION,
            "content-type": "application/json",
        }

    async def complete(self, req: CompletionRequest) -> CompletionResult:
        async with httpx.AsyncClient(timeout=180.0) as client:
            try:
                resp = await client.post(_API_URL, json=self._payload(req), headers=self._headers())
                raise_for_status_with_body(resp)
            except httpx.HTTPStatusError as exc:
                if not _is_temperature_deprecated(exc):
                    raise
                resp = await client.post(
                    _API_URL,
                    json=self._payload(req, include_temperature=False),
                    headers=self._headers(),
                )
                raise_for_status_with_body(resp)
            data = resp.json()

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        replay_blocks: list[dict[str, Any]] = []
        tool_calls: list[ToolCall] = []
        for block in data.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") in _THINKING_BLOCK_TYPES:
                replay_blocks.append(block)
                if block.get("thinking"):
                    thinking_parts.append(str(block["thinking"]))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=block.get("id", ""),
                        name=block.get("name", ""),
                        arguments=block.get("input", {}) or {},
                    )
                )
        usage_raw = data.get("usage") or {}
        usage = _input_usage(usage_raw)
        usage.tokens_out = int(usage_raw.get("output_tokens", 0) or 0)
        reasoning = "\n\n".join(thinking_parts).strip()
        return CompletionResult(
            text="".join(text_parts),
            tool_calls=tool_calls,
            usage=usage,
            stop_reason=_stop_reason(data.get("stop_reason", "stop")),
            provider=self.provider,
            model=req.model,
            reasoning=reasoning or None,
            replay_blocks=replay_blocks,
        )

    async def stream(self, req: CompletionRequest) -> AsyncIterator[CompletionChunk]:
        """Stream via Anthropic's own SSE event types (message_start,
        content_block_delta, message_delta, ...) -- unlike the OpenAI-shaped
        providers, each payload's meaning depends on its `event:` line, not
        just its `data:` body, and a tool call's id/name arrive once on
        content_block_start while its arguments stream afterward as
        text-fragment `input_json_delta`s on content_block_delta, keyed by
        the block's `index` -- the same index a tool_use block was assigned
        when it started, since Anthropic interleaves text and tool_use
        blocks by position rather than a separate tool-call channel.
        """
        payload = {**self._payload(req), "stream": True}
        # The rejection arrives from `araise_for_status_with_body` before any
        # SSE line has been parsed, so retrying is safe as long as nothing has
        # reached the caller yet -- `emitted` guards that the same way the
        # fallback chain (fallback.py) already does for a mid-stream failure.
        emitted = False
        try:
            async for chunk in self._stream_once(payload):
                emitted = True
                yield chunk
            return
        except httpx.HTTPStatusError as exc:
            if emitted or not _is_temperature_deprecated(exc):
                raise
        payload = {**self._payload(req, include_temperature=False), "stream": True}
        async for chunk in self._stream_once(payload):
            yield chunk

    async def _stream_once(self, payload: dict[str, Any]) -> AsyncIterator[CompletionChunk]:
        # message_start carries input_tokens; message_delta carries only
        # output_tokens (Anthropic never repeats the input count once it's
        # sent). The accumulator treats each chunk's usage as the new
        # cumulative total, not something to add across chunks, so
        # message_delta's own usage chunk must still carry the input count
        # forward or it reads as "0 input tokens" once message_delta's
        # smaller usage object overwrites message_start's. The same holds for
        # the cache split, which also arrives only on message_start.
        prompt = Usage()
        # Thinking blocks under construction, by content-block index: their
        # text and signature arrive as deltas, and only the finished block may
        # be replayed.
        thinking: dict[int, dict[str, Any]] = {}
        async with httpx.AsyncClient(timeout=180.0) as client:
            async with client.stream(
                "POST", _API_URL, json=payload, headers=self._headers()
            ) as resp:
                await araise_for_status_with_body(resp)
                event_type = ""
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("event:"):
                        event_type = line[len("event:") :].strip()
                        continue
                    # Whatever is skipped below (a comment, a `ping`, an event
                    # with nothing to forward) still shows the provider is
                    # alive: a heartbeat for the stall limit.
                    if not line.startswith("data:"):
                        yield heartbeat()
                        continue
                    try:
                        data = json.loads(line[len("data:") :].strip())
                    except (ValueError, TypeError):
                        logger.debug("skipping unparseable anthropic stream line: %r", line[:120])
                        yield heartbeat()
                        continue
                    block_done = _track_thinking_block(event_type, data, thinking)
                    if block_done is not None:
                        yield CompletionChunk(replay_blocks=[block_done])
                    chunk = _chunk_from_event(event_type, data)
                    if chunk is None:
                        yield heartbeat()
                        continue
                    if chunk.usage is not None:
                        if chunk.usage.tokens_in:
                            prompt = chunk.usage
                        elif event_type == "message_delta":
                            chunk.usage.tokens_in = prompt.tokens_in
                            chunk.usage.cache_read_tokens = prompt.cache_read_tokens
                            chunk.usage.cache_write_tokens = prompt.cache_write_tokens
                    yield chunk


def _track_thinking_block(
    event_type: str, data: dict[str, Any], open_blocks: dict[int, dict[str, Any]]
) -> dict[str, Any] | None:
    """Assemble streamed thinking blocks; return one once it is complete."""
    index = int(data.get("index", 0) or 0)
    if event_type == "content_block_start":
        block = data.get("content_block") or {}
        if block.get("type") in _THINKING_BLOCK_TYPES:
            open_blocks[index] = dict(block)
        return None
    if event_type == "content_block_delta" and index in open_blocks:
        delta = data.get("delta") or {}
        block = open_blocks[index]
        if delta.get("type") == "thinking_delta":
            block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking", ""))
        elif delta.get("type") == "signature_delta":
            block["signature"] = str(block.get("signature") or "") + str(delta.get("signature", ""))
        return None
    if event_type == "content_block_stop":
        return open_blocks.pop(index, None)
    return None


def _chunk_from_event(event_type: str, data: dict[str, Any]) -> CompletionChunk | None:
    """One (event, data) pair -> a chunk, or None if it carries nothing to forward."""
    if event_type == "message_start":
        usage_raw = (data.get("message") or {}).get("usage") or {}
        if not usage_raw:
            return None
        return CompletionChunk(usage=_input_usage(usage_raw))

    if event_type == "content_block_start":
        block = data.get("content_block") or {}
        if block.get("type") != "tool_use":
            return None
        return CompletionChunk(
            tool_calls=[
                ToolCallDelta(
                    index=int(data.get("index", 0) or 0),
                    id=block.get("id"),
                    name=block.get("name"),
                )
            ]
        )

    if event_type == "content_block_delta":
        delta = data.get("delta") or {}
        if delta.get("type") == "text_delta":
            return CompletionChunk(text=str(delta.get("text", "")))
        if delta.get("type") == "thinking_delta":
            return CompletionChunk(reasoning=str(delta.get("thinking", "")))
        if delta.get("type") == "input_json_delta":
            return CompletionChunk(
                tool_calls=[
                    ToolCallDelta(
                        index=int(data.get("index", 0) or 0),
                        arguments_fragment=str(delta.get("partial_json", "")),
                    )
                ]
            )
        return None

    if event_type == "message_delta":
        delta = data.get("delta") or {}
        usage_raw = data.get("usage") or {}
        chunk = CompletionChunk()
        carries = False
        if delta.get("stop_reason"):
            chunk.stop_reason = _stop_reason(delta["stop_reason"])
            carries = True
        if usage_raw:
            # This event's usage is output-tokens-only and cumulative -- the
            # input-token count already arrived on message_start and is not
            # repeated here, so merge rather than overwrite by leaving
            # tokens_in unset (0) and letting the accumulator's own "most
            # recent wins" rule work chunk to chunk instead.
            chunk.usage = Usage(tokens_out=int(usage_raw.get("output_tokens", 0) or 0))
            carries = True
        return chunk if carries else None

    return None
