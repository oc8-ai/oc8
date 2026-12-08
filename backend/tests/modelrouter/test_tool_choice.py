"""`ModelParams.tool_choice`: the one tool the model must call, in each
adapter's own words. Adapters without an equivalent leave it out, and a
choice naming a tool the request does not carry is never sent."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from oc8.modelrouter.adapters._openai_common import adapt_refused_payload, build_payload
from oc8.modelrouter.adapters.anthropic import AnthropicAdapter, _build_payload
from oc8.modelrouter.adapters.chatgpt_subscription import build_responses_payload
from oc8.modelrouter.adapters.ollama import _build_payload as ollama_payload
from oc8.modelrouter.adapters.openai import OpenAIAdapter, _responses_payload
from oc8.modelrouter.adapters.openai_compatible import OpenAICompatibleAdapter
from oc8.modelrouter.types import CompletionRequest, ModelParams, NeutralMessage, NeutralTool

_TOOL = NeutralTool(
    name="submit_decisions",
    description="Submit the answers.",
    parameters={"type": "object", "properties": {}},
)


def _req(
    provider: str,
    model: str,
    *,
    tool_choice: str | None = "submit_decisions",
    tools: list[NeutralTool] | None = None,
    extra: dict[str, Any] | None = None,
    reasoning: Any = None,
) -> CompletionRequest:
    return CompletionRequest(
        provider=provider,
        model=model,
        messages=[NeutralMessage(role="user", content="hi")],
        tools=[_TOOL] if tools is None else tools,
        params=ModelParams(
            temperature=0.0,
            max_tokens=256,
            tool_choice=tool_choice,
            extra=extra,
            reasoning=reasoning,
        ),
    )


def _capture(monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    async def fake_post(
        self: httpx.AsyncClient, url: str, json: Any = None, **kw: Any
    ) -> httpx.Response:
        sent.append(json)
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return sent


_OPENAI_BODY = {
    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
    "usage": {},
}
_ANTHROPIC_BODY = {
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {},
}


async def test_openai_puts_the_named_tool_choice_in_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _capture(monkeypatch, _OPENAI_BODY)
    await OpenAIAdapter(api_key="sk-test").complete(_req("openai", "gpt-5"))
    assert sent[0]["tool_choice"] == {
        "type": "function",
        "function": {"name": "submit_decisions"},
    }


async def test_openai_compatible_puts_the_named_tool_choice_in_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _capture(monkeypatch, _OPENAI_BODY)
    adapter = OpenAICompatibleAdapter(base_url="http://gateway.test/v1", api_key="k")
    await adapter.complete(_req("openai_compatible", "mistral-large"))
    assert sent[0]["tool_choice"] == {
        "type": "function",
        "function": {"name": "submit_decisions"},
    }


async def test_anthropic_puts_the_named_tool_choice_in_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _capture(monkeypatch, _ANTHROPIC_BODY)
    await AnthropicAdapter(api_key="sk-ant-test").complete(_req("anthropic", "claude-sonnet-5"))
    assert sent[0]["tool_choice"] == {"type": "tool", "name": "submit_decisions"}


def test_anthropic_never_forces_a_tool_while_thinking() -> None:
    # Anthropic refuses a forced tool next to extended thinking.
    payload = _build_payload(
        _req("anthropic", "claude-sonnet-5", extra={"thinking": {"type": "adaptive"}})
    )
    assert "thinking" in payload
    assert "tool_choice" not in payload


def test_openais_responses_payload_names_the_tool() -> None:
    expected = {"type": "function", "name": "submit_decisions"}
    assert _responses_payload(_req("openai", "gpt-6.2-sol"))["tool_choice"] == expected


def test_the_chatgpt_subscription_keeps_auto() -> None:
    # Never tried live with a named choice: it stays on "auto".
    assert build_responses_payload(_req("chatgpt_subscription", "gpt-5"))["tool_choice"] == "auto"


async def test_openais_responses_call_is_asked_again_with_auto_when_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []
    ok = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "x"}]}]}

    async def fake_post(
        self: httpx.AsyncClient, url: str, json: Any = None, **kw: Any
    ) -> httpx.Response:
        sent.append(json)
        request = httpx.Request("POST", url)
        if len(sent) == 1:
            body = {"error": {"message": "Invalid value.", "param": "tool_choice"}}
            return httpx.Response(400, json=body, request=request)
        return httpx.Response(200, json=ok, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    adapter = OpenAIAdapter(api_key="sk-test")
    result = await adapter._complete_responses(_req("openai", "gpt-6.2-sol"))
    assert result.text == "x"
    assert sent[0]["tool_choice"] == {"type": "function", "name": "submit_decisions"}
    assert sent[1]["tool_choice"] == "auto"


async def test_openais_responses_call_is_not_retried_for_an_unrelated_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_post(
        self: httpx.AsyncClient, url: str, json: Any = None, **kw: Any
    ) -> httpx.Response:
        sent.append(json)
        body = {"error": {"message": "input is empty", "param": "input"}}
        return httpx.Response(400, json=body, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    with pytest.raises(httpx.HTTPStatusError):
        await OpenAIAdapter(api_key="sk-test")._complete_responses(_req("openai", "gpt-6.2-sol"))
    assert len(sent) == 1


def test_ollama_has_no_equivalent_and_ignores_it() -> None:
    payload = ollama_payload(_req("ollama", "mistral:latest"), stream=False)
    assert "tool_choice" not in payload
    assert payload["tools"]


@pytest.mark.parametrize(
    "req",
    [
        _req("openai", "gpt-5", tool_choice=None),
        _req("openai", "gpt-5", tools=[]),
        _req("openai", "gpt-5", tool_choice="not_a_tool_of_this_request"),
    ],
    ids=["none", "no_tools", "unknown_tool"],
)
def test_no_choice_without_a_matching_tool(req: CompletionRequest) -> None:
    assert "tool_choice" not in build_payload(req)
    assert "tool_choice" not in _build_payload(req)
    # The Responses API keeps its "auto" where it had one.
    assert _responses_payload(req).get("tool_choice") in (None, "auto")


def test_the_named_choice_wins_over_an_operators_extra() -> None:
    req = _req("openai_compatible", "m", extra={"tool_choice": "none"})
    assert build_payload(req)["tool_choice"]["function"]["name"] == "submit_decisions"
    assert _build_payload(req)["tool_choice"]["name"] == "submit_decisions"
    # Without a choice of oc8's own, the operator's key still passes as before.
    plain = _req("openai_compatible", "m", tool_choice=None, extra={"tool_choice": "none"})
    assert build_payload(plain)["tool_choice"] == "none"


def _refusal(body: dict[str, Any]) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://gateway.test/v1/chat/completions")
    response = httpx.Response(400, json=body, request=request)
    return httpx.HTTPStatusError("400", request=request, response=response)


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "tool_choice is not supported"}},
        {"error": {"message": "Unrecognized request argument supplied: tool_choice"}},
        {"error": {"message": "tool_choice must be one of auto or none"}},
        {"error": {"message": "Invalid value.", "param": "tool_choice"}},
    ],
    ids=["not_supported", "unrecognized", "must_be", "param"],
)
def test_a_gateway_that_refuses_tool_choice_is_asked_again_without_it(
    body: dict[str, Any],
) -> None:
    payload = build_payload(_req("openai_compatible", "m"))
    adapted = adapt_refused_payload(payload, _refusal(body))
    assert adapted is not None
    assert "tool_choice" not in adapted
    assert adapted["tools"] == payload["tools"]


@pytest.mark.parametrize(
    "body",
    [
        # An unrelated refusal that merely echoes the request.
        {
            "error": {
                "message": "messages[1].content is empty; request was "
                '{"tool_choice": {"type": "function"}}',
                "param": "messages",
            }
        },
        {"error": {"message": "context length exceeded (tool_choice set)"}},
    ],
    ids=["echoed_request", "mentioned_in_passing"],
)
def test_an_unrelated_400_that_mentions_tool_choice_is_not_adapted(
    body: dict[str, Any],
) -> None:
    payload = build_payload(_req("openai_compatible", "m"))
    assert adapt_refused_payload(payload, _refusal(body)) is None


def test_a_temperature_refusal_still_drops_temperature_first() -> None:
    payload = build_payload(_req("openai_compatible", "m"))
    body = {"error": {"message": "temperature is not supported", "param": "temperature"}}
    adapted = adapt_refused_payload(payload, _refusal(body))
    assert adapted is not None
    assert "temperature" not in adapted and "tool_choice" in adapted


async def test_openais_responses_stream_is_asked_again_with_auto_when_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The named choice is refused before any event: the stream is asked
    again with "auto", and nothing reaches the caller twice."""
    from oc8.modelrouter.adapters import openai as openai_adapter

    sent: list[dict[str, Any]] = []

    async def fake_stream(
        url: str, payload: dict[str, Any], headers: dict[str, str], **_k: Any
    ) -> Any:
        sent.append(payload)
        if len(sent) == 1:
            request = httpx.Request("POST", url)
            body = {"error": {"message": "Invalid value.", "param": "tool_choice"}}
            raise httpx.HTTPStatusError(
                "400", request=request, response=httpx.Response(400, json=body, request=request)
            )
        yield "chunk-a"
        yield "chunk-b"

    monkeypatch.setattr(openai_adapter, "stream_responses_sse", fake_stream)
    adapter = OpenAIAdapter(api_key="sk-test")
    got = [c async for c in adapter._stream_responses(_req("openai", "gpt-6.2-sol"))]
    assert got == ["chunk-a", "chunk-b"]
    assert sent[0]["tool_choice"] == {"type": "function", "name": "submit_decisions"}
    assert sent[1]["tool_choice"] == "auto"
    assert len(sent) == 2


async def test_a_responses_stream_error_after_an_event_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from oc8.modelrouter.adapters import openai as openai_adapter

    sent: list[dict[str, Any]] = []

    async def fake_stream(
        url: str, payload: dict[str, Any], headers: dict[str, str], **_k: Any
    ) -> Any:
        sent.append(payload)
        yield "chunk-a"
        request = httpx.Request("POST", url)
        body = {"error": {"message": "Invalid value.", "param": "tool_choice"}}
        raise httpx.HTTPStatusError(
            "400", request=request, response=httpx.Response(400, json=body, request=request)
        )

    monkeypatch.setattr(openai_adapter, "stream_responses_sse", fake_stream)
    got: list[Any] = []
    with pytest.raises(httpx.HTTPStatusError):
        async for c in OpenAIAdapter(api_key="sk-test")._stream_responses(
            _req("openai", "gpt-6.2-sol")
        ):
            got.append(c)
    assert got == ["chunk-a"]
    assert len(sent) == 1
