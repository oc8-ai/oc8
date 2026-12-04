"""view_images in the in-process engine: the agent has no /workspace there,
so it names its run files (an id, `file:<id>` or a unique name), and a model
that sees images is shown them as one user message after every tool result of
the turn. A model that cannot see images is never offered the tool."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.modelrouter import ToolCall
from oc8.modelrouter.types import CompletionResult, ImagePart, TextPart, Usage
from tests.api.test_internal_agent import _as_stream, _plain_agent_run

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x03\x00\x00\x00\x02\x08\x02\x00\x00\x00"


class _Model:
    """A scripted model: records what each completion was sent."""

    def __init__(self, script: list[list[ToolCall]]) -> None:
        self.script = script
        self.seen: list[dict[str, Any]] = []

    async def complete(self, *args: object, **kw: Any) -> CompletionResult:
        # A copy: the engine keeps appending to the same list.
        self.seen.append({**kw, "messages": list(kw["messages"])})
        calls = self.script.pop(0) if self.script else []
        return CompletionResult(
            text="" if calls else "Fertig.",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="ollama",
            model="m",
        )


async def _config(db: Any, tenant: uuid.UUID, *, vision: bool, model: str) -> m.ModelConfig:
    cfg = m.ModelConfig(
        tenant_id=tenant,
        provider="ollama",
        model=model,
        locality="local",
        params={"supports_vision": True} if vision else {},
    )
    db.add(cfg)
    await db.flush()
    return cfg


async def _run_file(
    db: Any, tenant: uuid.UUID, run: m.AgentRun, name: str, data: bytes, store: dict[str, bytes]
) -> m.FileAttachment:
    key = f"t/{uuid.uuid4()}"
    store[key] = data
    row = m.FileAttachment(
        tenant_id=tenant,
        owner_type="agent_run",
        owner_id=run.id,
        bucket_key=key,
        filename=name,
        content_type="image/png",
        size_bytes=len(data),
        is_image=True,
    )
    db.add(row)
    await db.flush()
    return row


def _patch(monkeypatch: pytest.MonkeyPatch, model: _Model, store: dict[str, bytes]) -> None:
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback", _as_stream(model.complete)
    )

    async def _get(key: str) -> bytes:
        return store[key]

    monkeypatch.setattr("oc8.storage.s3.get_object", _get)


def _offered(kw: dict[str, Any]) -> set[str]:
    return {t.name for t in kw["tools"]}


async def test_a_vision_model_sees_a_run_file_after_the_turns_tool_results(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        row = await _run_file(db, tenant, run, "slide-1.png", PNG + b"\x00" * 100, store)
        model = _Model(
            [
                [
                    ToolCall(id="c1", name="view_images", arguments={"paths": [f"file:{row.id}"]}),
                    ToolCall(id="c2", name="todo_write", arguments={"todos": []}),
                ]
            ]
        )
        _patch(monkeypatch, model, store)
        result = await run_agent(
            db, agent=agent, task_text="Look at the slide", tenant_id=tenant, run_id=run.id
        )

    assert result.status == "done", result.output
    assert "view_images" in _offered(model.seen[0])
    tool = next(t for t in model.seen[0]["tools"] if t.name == "view_images")
    assert "/workspace" not in tool.description
    sent = model.seen[1]["messages"]
    roles = [msg.role for msg in sent[-4:]]
    assert roles == ["assistant", "tool", "tool", "user"]
    shown = sent[-3].content
    assert isinstance(shown, str) and "] Showing 1 image(s): file:" in shown
    images = [p for p in sent[-1].content if isinstance(p, ImagePart)]
    assert len(images) == 1
    assert images[0].data.startswith(PNG)
    assert images[0].viewed_path == f"file:{row.id}"
    assert isinstance(sent[-1].content[0], TextPart)
    assert model.seen[1]["needs_vision"] is True
    # The trace keeps text only, never the bytes.
    assert "base64" not in str(result.tool_calls)


async def test_a_run_file_that_is_no_image_is_refused(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        await _run_file(db, tenant, run, "fake.png", b"MZ\x90\x00 an executable", store)
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": ["fake.png", "nope.png"]})]]
        )
        _patch(monkeypatch, model, store)
        await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    sent = model.seen[1]["messages"]
    assert sent[-1].role == "tool"
    assert isinstance(sent[-1].content, str)
    assert "ERROR from oc8 (view_images): no image could be shown." in sent[-1].content
    assert "fake.png: not a PNG, JPEG or WebP image" in sent[-1].content
    assert "nope.png" in sent[-1].content
    assert not any(
        isinstance(p, ImagePart)
        for msg in sent
        if isinstance(msg.content, list)
        for p in msg.content
    )
    assert model.seen[1]["needs_vision"] is False


async def test_a_model_without_vision_is_not_offered_the_tool(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=False, model="text")).id
        row = await _run_file(db, tenant, run, "slide-1.png", PNG, store)
        # It calls the tool anyway: refused, nothing shown.
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]})]]
        )
        _patch(monkeypatch, model, store)
        await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert all("view_images" not in _offered(kw) for kw in model.seen)
    sent = model.seen[1]["messages"]
    assert sent[-1].role == "tool"
    assert isinstance(sent[-1].content, str)
    assert "ERROR from oc8 (view_images)" in sent[-1].content
    assert "see images" in sent[-1].content
    assert not any(isinstance(msg.content, list) for msg in sent[-1:])


async def test_an_auto_config_routes_a_step_with_viewed_images_to_a_vision_tier(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        fast = await _config(db, tenant, vision=False, model="small")
        strong = await _config(db, tenant, vision=True, model="eyes")
        auto = m.ModelConfig(
            tenant_id=tenant,
            provider="auto",
            model="router",
            locality="cloud",
            params={"tiers": {"fast": str(fast.id), "strong": str(strong.id)}},
        )
        db.add(auto)
        await db.flush()
        agent.model_config_id = auto.id
        row = await _run_file(db, tenant, run, "chart.png", PNG, store)
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]})]]
        )
        _patch(monkeypatch, model, store)
        await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert "view_images" in _offered(model.seen[0])
    assert model.seen[1]["needs_vision"] is True
    assert model.seen[1]["primary"].model == "eyes"


async def test_with_no_vision_tier_left_the_viewed_image_becomes_a_note(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        fast = await _config(db, tenant, vision=False, model="small")
        strong = await _config(db, tenant, vision=True, model="eyes")
        auto = m.ModelConfig(
            tenant_id=tenant,
            provider="auto",
            model="router",
            locality="cloud",
            params={"tiers": {"fast": str(fast.id), "strong": str(strong.id)}},
        )
        db.add(auto)
        await db.flush()
        agent.model_config_id = auto.id
        row = await _run_file(db, tenant, run, "chart.png", PNG, store)
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]})]]
        )
        first = model.complete

        async def _then_the_vision_tier_goes_down(*args: object, **kw: Any) -> CompletionResult:
            result = await first(*args, **kw)
            strong.health = {"status": "error"}
            return result

        monkeypatch.setattr(model, "complete", _then_the_vision_tier_goes_down)
        _patch(monkeypatch, model, store)
        result = await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert result.status == "done", result.output
    last = model.seen[1]["messages"][-1]
    assert last.role == "user"
    assert not any(isinstance(p, ImagePart) for p in last.content)
    texts = " ".join(getattr(p, "text", "") for p in last.content)
    assert f"[image {row.id} not shown: no model that can see images is available.]" in texts
    assert model.seen[1]["needs_vision"] is False
    assert model.seen[1]["primary"].model == "small"
