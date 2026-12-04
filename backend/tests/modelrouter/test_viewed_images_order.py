"""Images an agent viewed reach the model as ONE user message after every tool
result of the turn -- no provider takes an image inside a tool result. Each
adapter must turn that transcript into a request its provider accepts: every
call answered before the images, the images intact."""

from __future__ import annotations

import base64
from typing import Any

from oc8.agent.view_images import ViewedImage, queue_viewed_images, viewed_images_content
from oc8.api.v1.internal_agent import _from_message, _to_messages
from oc8.modelrouter.adapters._openai_common import TOOL_BRIDGE_CONTENT, to_openai_messages
from oc8.modelrouter.adapters.anthropic import _to_anthropic_messages
from oc8.modelrouter.adapters.chatgpt_subscription import to_responses_input
from oc8.modelrouter.adapters.ollama import _message_to_ollama
from oc8.modelrouter.types import ImagePart, NeutralMessage, ToolCall

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x03\x00\x00\x00\x02\x08\x02\x00\x00\x00"
B64 = base64.b64encode(PNG).decode()


def _turn() -> list[NeutralMessage]:
    """A turn of three calls, view_images in the middle, as /step sends it on
    the next step: the transcript's JSON form read back."""
    transcript: list[dict[str, Any]] = [
        _from_message(NeutralMessage(role="system", content="You build decks.")),
        _from_message(NeutralMessage(role="user", content="Build the deck.")),
        _from_message(
            NeutralMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCall(id="c1", name="run_shell", arguments={"command": "render"}),
                    ToolCall(
                        id="c2", name="view_images", arguments={"paths": ["/workspace/tmp/s1.png"]}
                    ),
                    ToolCall(id="c3", name="todo_write", arguments={"todos": []}),
                ],
            )
        ),
        _from_message(NeutralMessage(role="tool", content="exit_code=0", tool_call_id="c1")),
        _from_message(
            NeutralMessage(
                role="tool",
                content="Showing 1 image(s): /workspace/tmp/s1.png (3x2).",
                tool_call_id="c2",
                name="view_images",
            )
        ),
        _from_message(NeutralMessage(role="tool", content="ok", tool_call_id="c3")),
    ]
    pending = queue_viewed_images([], [ViewedImage("/workspace/tmp/s1.png", "image/png", PNG)])
    transcript.append({"role": "user", "content": viewed_images_content(pending, None)})
    return _to_messages(transcript)


def test_the_image_message_round_trips_with_its_marker() -> None:
    last = _turn()[-1]
    assert last.role == "user"
    assert isinstance(last.content, list)
    image = last.content[1]
    assert isinstance(image, ImagePart)
    assert (image.data, image.content_type, image.viewed_path) == (
        PNG,
        "image/png",
        "/workspace/tmp/s1.png",
    )
    again = _from_message(last)["content"][1]
    assert again["source"] == "view_images"
    assert again["path"] == "/workspace/tmp/s1.png"


def test_openai_style_answers_every_call_before_the_images() -> None:
    sent = to_openai_messages(_turn())
    assert [m["role"] for m in sent] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
        "assistant",
        "user",
    ]
    assert [m["tool_call_id"] for m in sent if m["role"] == "tool"] == ["c1", "c2", "c3"]
    assert sent[6]["content"] == TOOL_BRIDGE_CONTENT
    blocks = sent[7]["content"]
    assert [b["type"] for b in blocks] == ["text", "image_url"]
    assert blocks[1]["image_url"]["url"] == f"data:image/png;base64,{B64}"


def test_anthropic_answers_every_call_before_the_images() -> None:
    _system, sent = _to_anthropic_messages(_turn())
    assert [m["role"] for m in sent] == ["user", "assistant", "user", "user", "user", "user"]
    # Consecutive user turns are one turn to the API: the results come first.
    blocks = [b for m in sent[2:] for b in m["content"]]
    assert [b["type"] for b in blocks] == [
        "tool_result",
        "tool_result",
        "tool_result",
        "text",
        "image",
    ]
    assert [b["tool_use_id"] for b in blocks[:3]] == ["c1", "c2", "c3"]
    assert blocks[4]["source"] == {"type": "base64", "media_type": "image/png", "data": B64}


def test_ollama_answers_every_call_before_the_images() -> None:
    sent = [_message_to_ollama(m) for m in _turn()]
    assert [m["role"] for m in sent] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
        "user",
    ]
    assert len(sent[2]["tool_calls"]) == 3
    assert sent[6]["images"] == [B64]
    assert "/workspace/tmp/s1.png" in sent[6]["content"]
    assert all("images" not in m for m in sent[:6])


def test_the_responses_api_answers_every_call_before_the_images() -> None:
    _instructions, items = to_responses_input(_turn())
    kinds = [i.get("role") or i["type"] for i in items]
    assert kinds == [
        "user",
        "function_call",
        "function_call",
        "function_call",
        "function_call_output",
        "function_call_output",
        "function_call_output",
        "user",
    ]
    assert [i["call_id"] for i in items if i["type"] == "function_call_output"] == [
        "c1",
        "c2",
        "c3",
    ]
    parts = items[-1]["content"]
    assert [p["type"] for p in parts] == ["input_text", "input_image"]
    assert parts[1]["image_url"] == f"data:image/png;base64,{B64}"
