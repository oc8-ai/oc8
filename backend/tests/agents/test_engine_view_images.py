"""view_images in the in-process engine: the agent has no /workspace there,
so it names its run files (an id, `file:<id>` or a unique name), and a model
that sees images is shown them as one user message after every tool result of
the turn. A model that cannot see images is never offered the tool."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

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
    # Audit events are staged and written on commit: read them afterwards.
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run.id)
        assert stored is not None
        stored_calls = json.dumps(stored.context.get("toolCalls") or [])
        events = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.tenant_id == tenant)))
            .scalars()
            .all()
        )
        audit = json.dumps([e.resource for e in events], default=str)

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
    # The trace, the run's tool-call rows and the audit keep text only,
    # never the bytes (PNG magic, or its base64 form).
    assert events
    for kept in (json.dumps(result.tool_calls, default=str), stored_calls, audit):
        assert "iVBORw0KGgo" not in kept
        assert "\\x89PNG" not in kept and "\x89PNG" not in kept and "\\u0089PNG" not in kept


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


async def test_many_views_across_turns_send_at_most_four_viewed_images(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        rows = [
            await _run_file(db, tenant, run, f"s{i}.png", PNG + bytes([i]) * 10, store)
            for i in range(6)
        ]
        ids = [str(r.id) for r in rows]
        model = _Model(
            [
                [ToolCall(id="c1", name="view_images", arguments={"paths": ids[:4]})],
                [ToolCall(id="c2", name="view_images", arguments={"paths": ids[4:]})],
            ]
        )
        _patch(monkeypatch, model, store)
        result = await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert result.status == "done", result.output

    def viewed(messages: list[Any]) -> list[ImagePart]:
        return [
            p
            for msg in messages
            if isinstance(msg.content, list)
            for p in msg.content
            if isinstance(p, ImagePart) and p.viewed_path is not None
        ]

    assert len(viewed(model.seen[1]["messages"])) == 4
    last = viewed(model.seen[2]["messages"])
    # Six viewed in all: the newest four are sent, the two oldest are a note.
    assert [p.viewed_path for p in last] == ids[2:]
    texts = " ".join(
        getattr(p, "text", "")
        for msg in model.seen[2]["messages"]
        if isinstance(msg.content, list)
        for p in msg.content
    )
    assert f"[image {ids[0]} omitted: only the 4 most recent are kept]" in texts


async def test_a_refused_call_reads_no_file(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.authz.pdp import Decision, Effect

    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        row = await _run_file(db, tenant, run, "s.png", PNG, store)
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]})]]
        )
        _patch(monkeypatch, model, store)
        reads: list[str] = []

        async def _get(key: str) -> bytes:
            reads.append(key)
            return store[key]

        monkeypatch.setattr("oc8.storage.s3.get_object", _get)
        monkeypatch.setattr(
            "oc8.agent.engine._authorize", lambda *a, **k: Decision(Effect.DENY, "not here")
        )
        await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert reads == []
    answer = model.seen[1]["messages"][-1]
    assert answer.role == "tool" and "not here" in str(answer.content)


async def _auto(
    db: Any, tenant: uuid.UUID, *, cloud_tier: bool = False
) -> tuple[m.ModelConfig, m.ModelConfig, m.ModelConfig]:
    """An Auto config (fast "small" without vision, strong "eyes" with it);
    the strong tier labelled cloud when `cloud_tier`."""
    fast = await _config(db, tenant, vision=False, model="small")
    strong = await _config(db, tenant, vision=True, model="eyes")
    if cloud_tier:
        strong.locality = "cloud"
    auto = m.ModelConfig(
        tenant_id=tenant,
        provider="auto",
        model="router",
        # The Auto row's own label promises nothing either way.
        locality="local",
        params={"tiers": {"fast": str(fast.id), "strong": str(strong.id)}},
    )
    db.add(auto)
    await db.flush()
    return auto, fast, strong


async def test_a_routing_failure_that_is_not_vision_fails_the_run_without_a_vision_note(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        auto, fast, strong = await _auto(db, tenant)
        agent.model_config_id = auto.id
        row = await _run_file(db, tenant, run, "chart.png", PNG, store)
        model = _Model(
            [[ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]})]]
        )
        first = model.complete

        async def _then_every_tier_goes_down(*args: object, **kw: Any) -> CompletionResult:
            result = await first(*args, **kw)
            fast.health = {"status": "error"}
            strong.health = {"status": "error"}
            return result

        monkeypatch.setattr(model, "complete", _then_every_tier_goes_down)
        _patch(monkeypatch, model, store)
        result = await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)

    assert result.status == "failed"
    assert result.output.startswith("Auto model router misconfigured: ")
    assert "see images" not in result.output
    # The model is never called again: no step went to the raw Auto config.
    assert len(model.seen) == 1


async def test_task_images_on_a_model_without_vision_do_not_need_vision(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preamble leaves the task's images out for a model that cannot see
    them; asking for vision anyway stripped every fallback without it."""
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {"t/task.png": PNG}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=False, model="text")).id
        model = _Model([])
        _patch(monkeypatch, model, store)
        result = await run_agent(
            db,
            agent=agent,
            task_text="What is in the picture?",
            tenant_id=tenant,
            run_id=run.id,
            task_images_raw=[{"bucket_key": "t/task.png", "content_type": "image/png"}],
        )

    assert result.status == "done", result.output
    assert model.seen[0]["needs_vision"] is False


async def test_task_images_on_a_vision_model_still_need_vision(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {"t/task.png": PNG}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        model = _Model([])
        _patch(monkeypatch, model, store)
        await run_agent(
            db,
            agent=agent,
            task_text="What is in the picture?",
            tenant_id=tenant,
            run_id=run.id,
            task_images_raw=[{"bucket_key": "t/task.png", "content_type": "image/png"}],
        )

    assert model.seen[0]["needs_vision"] is True


@pytest.mark.parametrize(("cloud_tier", "expected"), [(True, "cloud"), (False, "local")])
async def test_an_auto_config_is_local_only_when_every_tier_is(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, cloud_tier: bool, expected: str
) -> None:
    from oc8.agent import engine

    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    localities: list[str] = []
    real = engine.build_run_preamble

    async def _spy(*args: Any, **kw: Any) -> Any:
        localities.append(kw["model_locality"])
        return await real(*args, **kw)

    monkeypatch.setattr("oc8.agent.engine.build_run_preamble", _spy)
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        auto, _fast, _strong = await _auto(db, tenant, cloud_tier=cloud_tier)
        agent.model_config_id = auto.id
        model = _Model([])
        _patch(monkeypatch, model, store)
        await run_agent(db, agent=agent, task_text="Hallo", tenant_id=tenant, run_id=run.id)

    assert localities == [expected]


async def _view_then_ask(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, *, vision: bool
) -> tuple[list[str], dict[str, Any], list[Any], dict[str, Any]]:
    """A leg views six run files over two turns and parks on a question; the
    answered leg resumes. Returns the file ids, the context the parked leg
    left, the resumed leg's first request and the context after it."""
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=vision, model="llava")).id
        rows = [
            await _run_file(db, tenant, run, f"s{i}.png", PNG + bytes([i]) * 10, store)
            for i in range(6)
        ]
        ids = [str(r.id) for r in rows]
        model = _Model(
            [
                [ToolCall(id="c1", name="view_images", arguments={"paths": ids[:4]})],
                [ToolCall(id="c2", name="view_images", arguments={"paths": ids[4:]})],
                [ToolCall(id="c3", name="ask_user", arguments={"question": "Which logo?"})],
            ]
        )
        _patch(monkeypatch, model, store)
        parked = await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)
        assert parked.status == "waiting_for_input", parked.output
        await db.commit()
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run.id)
        assert stored is not None
        parked_context = dict(stored.context)

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent.id)
        resumed = _Model([])
        _patch(monkeypatch, resumed, store)
        await run_agent(
            db,
            agent=agent,
            task_text="Look\n\nClarifications:\nthe blue one",
            tenant_id=tenant,
            run_id=run.id,
        )
        await db.commit()
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run.id)
        assert stored is not None
        after = dict(stored.context)
    return ids, parked_context, list(resumed.seen[0]["messages"]), after


async def test_a_resumed_leg_sees_the_images_viewed_before_the_pause(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids, parked, sent, after = await _view_then_ask(app_session, monkeypatch, vision=True)

    assert [e["path"] for e in parked["carried_images"]] == ids[2:]
    resume_at = max(i for i, msg in enumerate(sent) if "the blue one" in str(msg.content))
    carried_at = next(
        i
        for i, msg in enumerate(sent)
        if isinstance(msg.content, list)
        and any(
            isinstance(p, TextPart) and p.text.startswith("Images you viewed before the pause:")
            for p in msg.content
        )
    )
    assert carried_at > resume_at
    assert sent[carried_at].role == "user"
    images = [
        p
        for msg in sent
        if isinstance(msg.content, list)
        for p in msg.content
        if isinstance(p, ImagePart)
    ]
    assert [p.viewed_path for p in images] == ids[2:]
    assert [p.data for p in images] == [PNG + bytes([i]) * 10 for i in range(2, 6)]
    assert "carried_images" not in after


async def test_a_resumed_leg_on_a_model_without_vision_gets_no_images(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ids, _parked, sent, after = await _view_then_ask(app_session, monkeypatch, vision=False)

    assert not any(
        isinstance(p, ImagePart)
        for msg in sent
        if isinstance(msg.content, list)
        for p in msg.content
    )
    assert "Images you viewed before the pause" not in " ".join(str(m.content) for m in sent)
    assert "carried_images" not in after


async def test_an_image_viewed_in_the_turn_that_pauses_is_carried(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """view_images and ask_user in one turn: the run pauses inside the turn,
    before its images are appended -- they are carried all the same."""
    tenant = uuid.uuid4()
    store: dict[str, bytes] = {}
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.model_config_id = (await _config(db, tenant, vision=True, model="llava")).id
        row = await _run_file(db, tenant, run, "logo.png", PNG + b"\x07" * 10, store)
        model = _Model(
            [
                [
                    ToolCall(id="c1", name="view_images", arguments={"paths": [str(row.id)]}),
                    ToolCall(id="c2", name="ask_user", arguments={"question": "This one?"}),
                ]
            ]
        )
        _patch(monkeypatch, model, store)
        parked = await run_agent(db, agent=agent, task_text="Look", tenant_id=tenant, run_id=run.id)
        assert parked.status == "waiting_for_input", parked.output
        await db.commit()

    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent.id)
        resumed = _Model([])
        _patch(monkeypatch, resumed, store)
        await run_agent(
            db,
            agent=agent,
            task_text="Look\n\nClarifications:\nyes",
            tenant_id=tenant,
            run_id=run.id,
        )

    images = [
        p
        for msg in resumed.seen[0]["messages"]
        if isinstance(msg.content, list)
        for p in msg.content
        if isinstance(p, ImagePart)
    ]
    assert [(p.viewed_path, p.data) for p in images] == [(str(row.id), PNG + b"\x07" * 10)]
