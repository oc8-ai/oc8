"""Provider-neutral request/response types."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant", "tool"]

#: How hard a model should think (spec 2026-11-11 §2). Provider-neutral: each
#: adapter maps it to its own API; see oc8.modelrouter.levels.
ReasoningLevel = Literal["fast", "balanced", "thorough"]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class TextPart:
    text: str


@dataclass
class ImagePart:
    data: bytes
    content_type: str  # e.g. "image/png"
    #: The workspace path of an image the agent looked at with `view_images`
    #: (`oc8.agent.view_images`); None for an image of the task itself. Only
    #: the run's transcript budget reads it -- adapters send the bytes alone.
    viewed_path: str | None = None


ContentPart = TextPart | ImagePart


@dataclass
class NeutralMessage:
    role: Role
    content: str | list[ContentPart] = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None  # set on role="tool" results
    name: str | None = None  # tool name on role="tool"
    #: Provider blocks an assistant turn must carry back verbatim on the next
    #: call (`CompletionResult.replay_blocks`), e.g. Anthropic's signed
    #: `thinking` blocks ahead of a `tool_use`. Opaque to everything except the
    #: adapter that produced them; every other adapter ignores the field, so
    #: reasoning is never fed back to a provider that does not require it.
    replay_blocks: list[dict[str, Any]] = field(default_factory=list)
    #: The prompt up to and including this message is worth a provider cache
    #: breakpoint (a chat's stable system prefix, its replayed turns). Only the
    #: Anthropic adapter acts on it; every other adapter ignores the field.
    cache_breakpoint: bool = False


@dataclass
class NeutralTool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (draft 2020-12)
    annotations: dict[str, Any] | None = None
    #: Where the tool takes a file of the run (`oc8.agent.run_files`), as
    #: plain JSON path steps (`encode_file_paths`): a property name, "*" for
    #: every array item, an index, or `{"other_than": [...]}` for a map's
    #: other values. Never sent to a model: core pins a file named by its name
    #: to its id before the call is authorised, and a run's container shell
    #: hands a workspace file over by id before the call leaves it.
    file_arguments: tuple[tuple[Any, ...], ...] = ()


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    #: The part of `tokens_out` the model spent on reasoning, where the
    #: provider reports it separately. None means "not reported", never zero.
    reasoning_tokens: int | None = None
    #: The parts of `tokens_in` the provider read from, or wrote to, its
    #: prompt cache. `tokens_in` stays the whole prompt; these sit inside it.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass
class CompletionResult:
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    stop_reason: str
    provider: str
    model: str
    #: What the model thought before answering, as plain text, for display
    #: only -- `reasoning_content`/`reasoning`, inline `<think>` tags or
    #: Anthropic `thinking` blocks, whichever the provider uses. None when the
    #: model reported none. Never sent back to a provider; see `replay_blocks`.
    reasoning: str | None = None
    #: Opaque provider blocks the NEXT call must repeat on this assistant turn
    #: (see `NeutralMessage.replay_blocks`). Empty for every provider that has
    #: no such continuity rule.
    replay_blocks: list[dict[str, Any]] = field(default_factory=list)
    #: The provider refused the reasoning level, so this answer came from one
    #: retry without it (`ModelRouter._retry_without_reasoning`). Recorded on
    #: the run step, where an admin sees it.
    reasoning_dropped: bool = False
    #: A tool call's arguments were cut off mid-JSON by the answer budget. The
    #: call is dropped rather than executed with half an argument list, and the
    #: runtimes' length retry treats this like an answer with nothing in it --
    #: the model was interrupted, not finished.
    truncated_tool_calls: bool = False


@dataclass
class ToolCallDelta:
    """A fragment of a streamed tool call.

    Arguments arrive split across chunks, so a fragment is NOT valid JSON on its
    own. ``index`` identifies which call it belongs to -- a model may stream
    several in parallel, and merging them by arrival order would corrupt both.
    ``id`` and ``name`` usually appear once, on the first fragment.
    """

    index: int
    id: str | None = None
    name: str | None = None
    arguments_fragment: str = ""


@dataclass
class CompletionChunk:
    """One incremental piece of a streamed completion.

    ``usage`` and ``stop_reason`` appear only on the final chunk(s). ``usage`` may
    stay None for the whole stream if the provider never reports it -- the caller
    must treat that as "unknown", never as zero, or a streamed run bills nothing.
    """

    text: str = ""
    tool_calls: list[ToolCallDelta] = field(default_factory=list)
    usage: Usage | None = None
    stop_reason: str | None = None
    #: A fragment of the model's reasoning, streamed separately from `text`.
    reasoning: str = ""
    #: Whole replay blocks (`CompletionResult.replay_blocks`), emitted by an
    #: adapter once a block is complete -- never as fragments.
    replay_blocks: list[dict[str, Any]] = field(default_factory=list)
    #: Stamped by ModelRouter.stream() with whatever resolve() actually
    #: decided (not every adapter sets these itself) so a caller
    #: reconstructing a CompletionResult from a stream -- oc8.modelrouter.
    #: accumulate -- knows which provider/model actually answered even
    #: after a BYOK downgrade or a mid-chain fallback, without threading
    #: that state through separately.
    provider: str | None = None
    model: str | None = None
    #: Set on one chunk ahead of a retry without the reasoning level.
    reasoning_dropped: bool = False
    #: A marker, not content: the provider sent something that is not
    #: forwarded (a keepalive, a ping, an event with nothing in it). An
    #: adapter yields one so the stall limit knows the provider is alive;
    #: `streaming.with_stall_limit` swallows it, so nothing past the router
    #: ever sees one (`streaming.heartbeat`).
    heartbeat: bool = False


@dataclass
class ModelParams:
    temperature: float = 0.2
    max_tokens: int = 1024
    #: Forwarded to the provider verbatim, whatever it currently accepts
    #: ("low"/"medium"/"high", a number-as-string, ...) -- unlike temperature
    #: there is no oc8-side notion of a valid range, since the provider owns
    #: that set and changes it without oc8's involvement. None omits the
    #: field entirely rather than sending a guessed default.
    effort: str | None = None
    #: How hard the model should think, provider-neutral (spec 2026-11-11).
    #: Built-in adapters map it to their own API; a capa adapter reads it
    #: itself. Wins over `effort` in every built-in adapter; None leaves each
    #: adapter on its `effort` behaviour. `resolve_params` never sets either
    #: one for a model that cannot think.
    reasoning: ReasoningLevel | None = None
    #: Free-form top-level request fields an operator wants forwarded verbatim
    #: (e.g. OpenRouter's `provider`/`top_p`) that oc8 has no named field for.
    #: Merged into the outbound payload strictly AFTER every named field, so a
    #: key that collides with one oc8 already sets (model/messages/tools/...)
    #: is dropped rather than clobbering it -- see each adapter's payload
    #: builder. None/empty omits the merge entirely.
    extra: dict[str, Any] | None = None
    #: The name of one of the request's tools the model must call, or None
    #: for the provider's default (the model may answer without a tool).
    #: Adapters with an equivalent send it in their own words (OpenAI's and
    #: compatible servers' named `tool_choice`, Anthropic's `{"type": "tool"}`,
    #: the Responses API's named function); the others ignore it. A name that
    #: is not among the request's tools is never sent (`forced_tool`).
    tool_choice: str | None = None


def forced_tool(req: CompletionRequest) -> str | None:
    """`req.params.tool_choice` when it names one of `req.tools`, else None:
    a provider refuses a forced tool the request does not carry."""
    name = req.params.tool_choice
    if not name or not any(t.name == name for t in req.tools):
        return None
    return name


def with_prompt_cache_key(params: ModelParams, cache_key: str | None) -> ModelParams:
    if not cache_key:
        return params
    extra = dict(params.extra or {})
    extra["prompt_cache_key"] = cache_key
    return replace(params, extra=extra)


@dataclass
class CompletionRequest:
    provider: str
    model: str
    messages: list[NeutralMessage]
    tools: list[NeutralTool] = field(default_factory=list)
    params: ModelParams = field(default_factory=ModelParams)
    tenant_id: uuid.UUID | None = None
    agent_id: uuid.UUID | None = None
    request_id: uuid.UUID | None = None
    contains_restricted: bool = False
    base_url: str | None = None
    api_key: str | None = None
    #: The model config's locality is "local": a server on the operator's own
    #: hardware, whatever provider speaks to it. Only read for the stream
    #: stall limit (a local runtime may load the model before its first
    #: token); dispatch and the restricted-content guard go by the provider.
    local_model: bool = False


class ModelAdapter(Protocol):
    provider: str

    async def complete(self, req: CompletionRequest) -> CompletionResult: ...
