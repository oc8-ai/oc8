"""An abandoned stream is booked on the model that was streaming.

After a fallback that is not the model the step started with, and the usage
record -- and with it the token weight -- must name the one that ran."""

from __future__ import annotations

from oc8.agent.harness.wrap_up import abandoned_model, given_up_step
from oc8.modelrouter.streaming import StreamEndedEarly
from oc8.modelrouter.types import CompletionResult, NeutralMessage, Usage


def _ended(provider: str, model: str) -> StreamEndedEarly:
    exc = StreamEndedEarly("closed")
    exc.partial = CompletionResult(
        text="",
        tool_calls=[],
        usage=Usage(tokens_in=100, tokens_out=0),
        stop_reason="",
        provider=provider,
        model=model,
    )
    return exc


def test_the_model_that_was_streaming_is_the_one_named() -> None:
    exc = _ended("provider-b", "model-b")
    assert abandoned_model(exc, "provider-a", "model-a") == ("provider-b", "model-b")


def test_a_stream_that_sent_nothing_keeps_the_model_that_was_asked() -> None:
    assert abandoned_model(_ended("", ""), "provider-a", "model-a") == ("provider-a", "model-a")
    assert abandoned_model(StreamEndedEarly("closed"), "provider-a", "model-a") == (
        "provider-a",
        "model-a",
    )


def test_the_empty_step_of_a_given_up_stream_names_the_streaming_model() -> None:
    result, _silent, _note = given_up_step(
        _ended("provider-b", "model-b"),
        provider="provider-a",
        model="model-a",
        messages=[NeutralMessage(role="user", content="hi")],
        turn_text="hi",
        waited_s=0.0,
        stall_seconds=60.0,
    )
    assert (result.provider, result.model) == ("provider-b", "model-b")
    assert result.usage.tokens_in == 100
