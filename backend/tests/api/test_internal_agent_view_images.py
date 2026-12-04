"""view_images through the isolated runtime's /step and /tools: offered only
to a model that sees images, the images shown as one user message after the
turn's tool results on a model that sees them, and the stored transcript kept
bounded however often the agent looks."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.modelrouter import ToolCall
from oc8.modelrouter.types import CompletionResult, ImagePart, Usage
from tests.api.test_internal_agent import _agent_token, _as_stream, _plain_agent_run

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x03\x00\x00\x00\x02\x08\x02\x00\x00\x00"


def _png(n: int) -> bytes:
    """A distinct small PNG per call, so a kept image can be told apart."""
    return PNG + n.to_bytes(4, "big") + b"\x00" * 2000


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _view(call_id: str, *paths: str) -> ToolCall:
    return ToolCall(id=call_id, name="view_images", arguments={"paths": list(paths)})


def _shown(*items: tuple[str, bytes]) -> dict[str, Any]:
    return {
        "images": [
            {"path": path, "content_type": "image/png", "data_b64": _b64(data)}
            for path, data in items
        ],
        "errors": [],
    }


class _Model:
    """A scripted model: records what each completion was sent."""

    def __init__(self) -> None:
        self.script: list[list[ToolCall]] = []
        self.seen: list[dict[str, Any]] = []

    async def complete(self, *args: object, **kw: Any) -> CompletionResult:
        self.seen.append(kw)
        calls = self.script.pop(0) if self.script else []
        return CompletionResult(
            text="" if calls else "Fertig.",
            tool_calls=calls,
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if calls else "stop",
            provider="ollama",
            model="m",
        )


async def _vision_config(db: Any, tenant: uuid.UUID, *, vision: bool, **kw: Any) -> m.ModelConfig:
    cfg = m.ModelConfig(
        tenant_id=tenant,
        provider=kw.pop("provider", "ollama"),
        model=kw.pop("model", "llava"),
        locality="local",
        params={"supports_vision": True} if vision else {},
        **kw,
    )
    db.add(cfg)
    await db.flush()
    return cfg


async def _world(app_session: Any, *, vision: bool | str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A plain run whose agent is on a vision model (True), a model without
    vision (False), or an Auto config whose strong tier sees images ("auto")."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        if vision == "auto":
            fast = await _vision_config(db, tenant, vision=False, model="small")
            strong = await _vision_config(db, tenant, vision=True, model="eyes")
            cfg = m.ModelConfig(
                tenant_id=tenant,
                provider="auto",
                model="router",
                locality="cloud",
                params={"tiers": {"fast": str(fast.id), "strong": str(strong.id)}},
            )
            db.add(cfg)
            await db.flush()
        else:
            cfg = await _vision_config(db, tenant, vision=bool(vision))
        agent.model_config_id = cfg.id
        await db.flush()
        return tenant, agent.id, run.id


@asynccontextmanager
async def _client(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> AsyncIterator[Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://t",
            headers={"Authorization": f"Bearer {token}"},
        ) as c:

            async def step() -> dict[str, Any]:
                r = await c.post(f"/api/v1/internal/agent/{run_id}/step")
                assert r.status_code == 200, r.text
                return dict(r.json())

            async def tools(*calls: dict[str, Any]) -> list[dict[str, Any]]:
                r = await c.post(f"/api/v1/internal/agent/{run_id}/tools", json={"calls": calls})
                assert r.status_code == 200, r.text
                return list(r.json()["results"])

            yield step, tools


def _patch(monkeypatch: pytest.MonkeyPatch, model: _Model) -> None:
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(model.complete)
    )


async def _context(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    async with app_session(tenant) as db:
        row = await db.get(m.AgentRun, run_id)
        assert row is not None
        return dict(row.context)


def _offered(kw: dict[str, Any]) -> set[str]:
    return {t.name for t in kw["tools"]}


# ------------------------------------------------------------ Review Focus 1


@pytest.mark.asyncio
async def test_a_model_without_vision_never_sees_the_tool(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=False)
    model = _Model()
    # It calls the tool anyway: /step answers it, the shell never gets it.
    model.script = [[_view("c1", "/workspace/tmp/s1.png")]]
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        body = await step()
    assert all("view_images" not in _offered(kw) for kw in model.seen)
    assert "run_shell" in _offered(model.seen[0])
    assert body["tool_calls"] == []
    assert "view_images" not in body["local_allowed"]
    ctx = await _context(app_session, tenant, run_id)
    assert ctx["vision"] is False
    answer = next(e for e in ctx["transcript"] if e.get("tool_call_id") == "c1")
    assert "view_images is not available on this runtime" in answer["content"]


@pytest.mark.asyncio
async def test_a_model_with_vision_is_offered_the_tool_and_the_shell_may_run_it(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=True)
    model = _Model()
    model.script = [[_view("c1", "/workspace/tmp/s1.png")]]
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        body = await step()
    assert "view_images" in _offered(model.seen[0])
    assert body["local_allowed"] == ["view_images"]
    assert body["local_allowed_calls"] == ["c1"]
    assert (await _context(app_session, tenant, run_id))["vision"] is True


@pytest.mark.asyncio
async def test_an_auto_config_sees_images_when_one_tier_does_and_routes_there(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    model = _Model()
    model.script = [[_view("c1", "/workspace/tmp/s1.png")]]
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, tools):
        await step()
        await tools(
            {
                "id": "c1",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/s1.png"]},
                "local_result": _shown(("/workspace/tmp/s1.png", _png(1))),
            }
        )
        await step()
    assert "view_images" in _offered(model.seen[0])
    # The step that shows the image goes to the tier that sees it, and the
    # router's choice (its latch) is kept on the run.
    assert model.seen[1]["primary"].model == "eyes"
    latch = (await _context(app_session, tenant, run_id))["auto_router"]
    assert latch["tier"] == "strong"
    assert model.seen[1]["needs_vision"] is True
    assert any(isinstance(p, ImagePart) for p in model.seen[1]["messages"][-1].content)


@pytest.mark.asyncio
async def test_a_routed_step_with_no_vision_tier_left_tells_the_model(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    model = _Model()
    model.script = [[_view("c1", "/workspace/tmp/s1.png")]]
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, tools):
        await step()
        await tools(
            {
                "id": "c1",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/s1.png"]},
                "local_result": _shown(("/workspace/tmp/s1.png", _png(1))),
            }
        )
        # The vision tier goes down before the next step.
        async with app_session(tenant) as db:
            eyes = (
                await db.execute(select(m.ModelConfig).where(m.ModelConfig.model == "eyes"))
            ).scalar_one()
            eyes.health = {"status": "error"}
        await step()
    last = model.seen[1]["messages"][-1]
    assert last.role == "user"
    assert not any(isinstance(p, ImagePart) for p in last.content)
    texts = " ".join(getattr(p, "text", "") for p in last.content)
    assert (
        "[image /workspace/tmp/s1.png not shown: no model that can see images is available.]"
        in texts
    )
    assert model.seen[1]["needs_vision"] is False
    # The note goes to the tier the router picks without images -- a model it
    # can reach -- never to the raw Auto config.
    assert model.seen[1]["primary"].model == "small"
    assert (await _context(app_session, tenant, run_id))["auto_router"]["tier"] == "fast"


@pytest.mark.asyncio
async def test_tools_refuses_to_queue_images_for_a_run_without_vision(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=False)
    _patch(monkeypatch, _Model())
    async with _client(tenant, agent_id, run_id) as (step, tools):
        await step()
        [result] = await tools(
            {
                "id": "c9",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/s1.png"]},
                "local_result": _shown(("/workspace/tmp/s1.png", _png(1))),
            }
        )
    assert (
        "ERROR from oc8 (view_images): view_images needs a model that can see images"
        in (result["output"])
    )
    assert "pending_images" not in await _context(app_session, tenant, run_id)


# ------------------------------------------------------------ Review Focus 2


@pytest.mark.asyncio
async def test_the_server_refuses_what_the_shell_claims_is_an_image(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=True)
    _patch(monkeypatch, _Model())
    async with _client(tenant, agent_id, run_id) as (step, tools):
        await step()
        [fake, many] = await tools(
            {
                "id": "c1",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/x.png"]},
                "local_result": _shown(("/workspace/tmp/x.png", b"MZ\x90\x00 an executable")),
            },
            {
                "id": "c2",
                "name": "view_images",
                "arguments": {"paths": [f"/workspace/{i}.png" for i in range(10)]},
                "local_result": _shown(*[(f"/workspace/{i}.png", _png(i)) for i in range(10)]),
            },
        )
    assert "not a PNG, JPEG or WebP image" in fake["output"]
    assert "at most 4 images per call; 10 were given" in many["output"]
    assert "pending_images" not in await _context(app_session, tenant, run_id)


# ------------------------------------------------------------ Review Focus 3


@pytest.mark.asyncio
async def test_the_images_follow_every_tool_result_of_the_turn(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=True)
    model = _Model()
    model.script = [
        [
            ToolCall(id="c1", name="run_shell", arguments={"command": "render"}),
            _view("c2", "/workspace/tmp/s1.png", "/workspace/tmp/s2.png"),
            ToolCall(id="c3", name="run_shell", arguments={"command": "ls"}),
        ]
    ]
    _patch(monkeypatch, model)
    image = _png(7)
    async with _client(tenant, agent_id, run_id) as (step, tools):
        first = await step()
        assert first["local_allowed"] == ["run_shell", "view_images"]
        results = await tools(
            {
                "id": "c1",
                "name": "run_shell",
                "arguments": {"command": "render"},
                "local_result": {"stdout": "", "stderr": "", "exit_code": 0, "timed_out": False},
            },
            {
                "id": "c2",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/s1.png", "/workspace/tmp/s2.png"]},
                "local_result": {
                    **_shown(("/workspace/tmp/s1.png", image)),
                    "errors": [{"path": "/workspace/tmp/s2.png", "reason": "cannot be opened"}],
                },
            },
            {
                "id": "c3",
                "name": "run_shell",
                "arguments": {"command": "ls"},
                "local_result": {"stdout": "a", "stderr": "", "exit_code": 0, "timed_out": False},
            },
        )
        queued = await _context(app_session, tenant, run_id)
        await step()

    # The tool's own result is text: no bytes there, in the audit or the live log.
    assert "Showing 1 image(s): /workspace/tmp/s1.png (3x2)" in results[1]["output"]
    assert _b64(image) not in json.dumps(results)
    assert [e["path"] for e in queued["pending_images"]] == ["/workspace/tmp/s1.png"]
    assert _b64(image)[:60] not in json.dumps(queued.get("toolCalls", []))
    async with app_session(tenant) as db:
        events = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.tenant_id == tenant)))
            .scalars()
            .all()
        )
    assert events and all(_b64(image)[:60] not in json.dumps(e.resource) for e in events)

    sent = model.seen[1]["messages"]
    tail = [(msg.role, msg.tool_call_id) for msg in sent[-5:]]
    assert tail == [
        ("assistant", None),
        ("tool", "c1"),
        ("tool", "c2"),
        ("tool", "c3"),
        ("user", None),
    ]
    images = [p for p in sent[-1].content if isinstance(p, ImagePart)]
    assert [(p.data, p.viewed_path) for p in images] == [(image, "/workspace/tmp/s1.png")]
    assert model.seen[1]["needs_vision"] is True
    after = await _context(app_session, tenant, run_id)
    assert "pending_images" not in after


# ------------------------------------------------------------ Review Focus 4


@pytest.mark.asyncio
async def test_thirty_views_keep_the_stored_transcript_bounded(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=True)
    model = _Model()
    rounds = 30
    model.script = [
        [_view(f"v{i}", *[f"/workspace/tmp/{i}-{k}.png" for k in range(4)])] for i in range(rounds)
    ]
    _patch(monkeypatch, model)
    sizes: list[int] = []
    async with _client(tenant, agent_id, run_id) as (step, tools):
        body = await step()
        for i in range(rounds):
            [call] = body["tool_calls"]
            await tools(
                {
                    "id": call["id"],
                    "name": "view_images",
                    "arguments": call["arguments"],
                    "local_result": _shown(
                        *[
                            (path, _png(i * 4 + k))
                            for k, path in enumerate(call["arguments"]["paths"])
                        ]
                    ),
                }
            )
            body = await step()
            ctx = await _context(app_session, tenant, run_id)
            sizes.append(len(json.dumps(ctx["transcript"])))
    images = [
        part
        for msg in ctx["transcript"]
        if isinstance(msg.get("content"), list)
        for part in msg["content"]
        if part.get("type") == "image"
    ]
    assert [p["path"] for p in images] == [f"/workspace/tmp/29-{k}.png" for k in range(4)]
    # Each later round adds text only, never another image's bytes.
    per_round = (sizes[-1] - sizes[9]) / (rounds - 10)
    assert per_round < 2000
    # The last model call saw at most four images.
    sent = [
        p
        for msg in model.seen[-1]["messages"]
        if isinstance(msg.content, list)
        for p in msg.content
        if isinstance(p, ImagePart)
    ]
    assert len(sent) == 4


# ------------------------------------------------------- Auto on every step


@pytest.mark.asyncio
async def test_an_auto_config_is_routed_to_a_tier_on_a_step_without_images(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    primary = model.seen[0]["primary"]
    # A concrete tier, never the Auto config itself.
    assert primary.provider != "auto"
    assert primary.model in {"small", "eyes"}
    assert model.seen[0]["needs_vision"] is False
    latch = (await _context(app_session, tenant, run_id))["auto_router"]
    assert latch["tier"] in {"fast", "strong"}


@pytest.mark.asyncio
async def test_a_plain_config_is_sent_as_is_on_a_step_without_images(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision=False)
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    assert model.seen[0]["primary"].model == "llava"
    assert "auto_router" not in await _context(app_session, tenant, run_id)


async def _routed_world(
    app_session: Any, *, source: str, task: str, turn_message: str | None, remembers: bool
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An Auto run (fast "small", strong "eyes") of `source`, its agent
    remembering the strong tier when `remembers`."""
    from oc8.modelrouter.auto_router import store_agent_affinity

    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        if remembers:
            strong = (
                await db.execute(select(m.ModelConfig).where(m.ModelConfig.model == "eyes"))
            ).scalar_one()
            store_agent_affinity(agent, tier="strong", config_id=strong.id)
        ctx = {**run.context, "task": task}
        if turn_message is not None:
            ctx["turn_message"] = turn_message
        run.context = ctx
        run.source = source
    return tenant, agent_id, run_id


@pytest.mark.asyncio
async def test_a_chat_turn_is_routed_without_the_agents_remembered_tier(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _routed_world(
        app_session, source="chat", task="Wie spät ist es?", turn_message=None, remembers=True
    )
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    assert model.seen[0]["primary"].model == "small"


@pytest.mark.asyncio
async def test_a_run_nobody_chats_in_keeps_the_agents_remembered_tier(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _routed_world(
        app_session, source="manual", task="Wie spät ist es?", turn_message=None, remembers=True
    )
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    assert model.seen[0]["primary"].model == "eyes"


@pytest.mark.asyncio
async def test_a_chat_turn_is_judged_by_its_own_message_not_the_whole_task(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _routed_world(
        app_session,
        source="chat",
        task="Vorheriger Verlauf. " * 1000,
        turn_message="Danke!",
        remembers=False,
    )
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    assert model.seen[0]["primary"].model == "small"


@pytest.mark.asyncio
async def test_queued_and_stored_images_never_exceed_four_together(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between a turn's /tools and the next /step the run stores both the
    transcript and the images queued for that step: at most 4 in all."""
    from oc8.agent.view_images import KEEP_VIEWED_IMAGES

    tenant, agent_id, run_id = await _world(app_session, vision=True)
    model = _Model()
    model.script = [
        [_view(f"v{i}", *[f"/workspace/tmp/{i}-{k}.png" for k in range(3)])] for i in range(3)
    ]
    _patch(monkeypatch, model)

    def stored(ctx: dict[str, Any]) -> tuple[int, int]:
        kept = sum(
            1
            for msg in ctx["transcript"]
            if isinstance(msg.get("content"), list)
            for part in msg["content"]
            if part.get("type") == "image"
        )
        queued = sum(1 for e in ctx.get("pending_images", []) if e.get("data_b64"))
        return kept, queued

    counts: list[tuple[int, int]] = []
    async with _client(tenant, agent_id, run_id) as (step, tools):
        body = await step()
        for i in range(3):
            [call] = body["tool_calls"]
            await tools(
                {
                    "id": call["id"],
                    "name": "view_images",
                    "arguments": call["arguments"],
                    "local_result": _shown(
                        *[
                            (path, _png(i * 3 + k))
                            for k, path in enumerate(call["arguments"]["paths"])
                        ]
                    ),
                }
            )
            counts.append(stored(await _context(app_session, tenant, run_id)))
            body = await step()
            counts.append(stored(await _context(app_session, tenant, run_id)))
    assert all(kept + queued <= KEEP_VIEWED_IMAGES for kept, queued in counts), counts
    # After the second /tools: 3 queued, so only 1 of the 3 already shown stays.
    assert counts[2] == (1, 3)
    assert counts[-1] == (KEEP_VIEWED_IMAGES, 0)


# --------------------------------------------- Auto routing fails visibly


@pytest.mark.asyncio
async def test_an_auto_config_no_tier_can_take_fails_the_isolated_run(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before, the step went out with the Auto config itself (provider
    "auto", which no provider serves). Now the run fails, as in the engine."""
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    async with app_session(tenant) as db:
        for tier in (await db.execute(select(m.ModelConfig))).scalars():
            if tier.provider != "auto":
                tier.health = {"status": "error"}
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        body = await step()
    assert model.seen == []
    assert body["done"] is True
    assert body["status_override"] == "failed"
    assert body["text"].startswith("Auto model router misconfigured: ")
    ctx = await _context(app_session, tenant, run_id)
    assert ctx["isolated_result"] == {"status": "failed", "output": body["text"]}
    async with app_session(tenant) as db:
        activity = (
            (await db.execute(select(m.ActivityEvent).where(m.ActivityEvent.tenant_id == tenant)))
            .scalars()
            .all()
        )
    assert any("auto router misconfigured" in a.message for a in activity)


@pytest.mark.asyncio
async def test_a_routing_failure_that_is_not_vision_leaves_the_viewed_images_alone(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    model = _Model()
    model.script = [[_view("c1", "/workspace/tmp/s1.png")]]
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, tools):
        await step()
        await tools(
            {
                "id": "c1",
                "name": "view_images",
                "arguments": {"paths": ["/workspace/tmp/s1.png"]},
                "local_result": _shown(("/workspace/tmp/s1.png", _png(1))),
            }
        )
        # Every tier goes down -- not only the one that sees images.
        async with app_session(tenant) as db:
            for tier in (await db.execute(select(m.ModelConfig))).scalars():
                if tier.provider != "auto":
                    tier.health = {"status": "error"}
        body = await step()
    assert len(model.seen) == 1
    assert body["status_override"] == "failed"
    assert body["text"].startswith("Auto model router misconfigured: ")
    assert "see images" not in body["text"]
    transcript = json.dumps((await _context(app_session, tenant, run_id))["transcript"])
    assert "no model that can see images is available" not in transcript


# ------------------------------------------------- Auto locality, isolated


async def _restricted_world(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, *, cloud_tier: bool
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """An Auto run (fast "small", strong "eyes", the strong tier cloud when
    `cloud_tier`) whose agent may read a restricted knowledge chunk."""
    from oc8.knowledge.ingest import ingest_document
    from oc8.models.knowledge import EMBED_DIM

    class _FakeEmbedRouter:
        async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
            seed = sum(ord(ch) for ch in text) or 1
            return [float((seed + i) % 23) for i in range(EMBED_DIM)]

    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _FakeEmbedRouter())
    tenant, agent_id, run_id = await _world(app_session, vision="auto")
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        run = await db.get(m.AgentRun, run_id)
        assert agent is not None and run is not None
        dept = await db.get(m.Department, agent.department_id)
        assert dept is not None
        dept.frame = {"cleared_classes": ["public", "internal", "confidential", "restricted"]}
        auto = await db.get(m.ModelConfig, agent.model_config_id)
        assert auto is not None
        # The Auto row's own label promises nothing either way.
        auto.locality = "local"
        if cloud_tier:
            eyes = (
                await db.execute(select(m.ModelConfig).where(m.ModelConfig.model == "eyes"))
            ).scalar_one()
            eyes.locality = "cloud"
        kb = m.KnowledgeBase(tenant_id=tenant, name="Legal", embedding_model="nomic-embed-text")
        db.add(kb)
        await db.flush()
        await ingest_document(
            db,
            tenant_id=tenant,
            kb_id=kb.id,
            filename="a.txt",
            content="top secret merger terms",
            content_type="text/plain",
        )
        chunk = (await db.execute(select(m.KbChunk).where(m.KbChunk.kb_id == kb.id))).scalar_one()
        chunk.classification = "restricted"
        db.add(
            m.KnowledgeGrant(
                tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
            )
        )
        run.context = {**run.context, "task": "merger terms"}
    return tenant, agent_id, run_id


@pytest.mark.asyncio
@pytest.mark.parametrize(("cloud_tier", "restricted_in"), [(True, False), (False, True)])
async def test_an_auto_config_with_a_cloud_tier_leaves_restricted_material_out(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, cloud_tier: bool, restricted_in: bool
) -> None:
    """The isolated preamble judged an Auto config by the provider name
    "auto", which reads as local: restricted knowledge reached a run the
    router could send to a cloud tier. Local only when every tier is."""
    from oc8.agent import preamble

    localities: list[str] = []
    real = preamble.build_run_preamble

    async def _spy(*args: Any, **kw: Any) -> Any:
        localities.append(kw["model_locality"])
        return await real(*args, **kw)

    monkeypatch.setattr("oc8.api.v1.internal_agent.build_run_preamble", _spy)
    tenant, agent_id, run_id = await _restricted_world(
        app_session, monkeypatch, cloud_tier=cloud_tier
    )
    model = _Model()
    _patch(monkeypatch, model)
    async with _client(tenant, agent_id, run_id) as (step, _tools):
        await step()
    assert localities == ["cloud" if cloud_tier else "local"]
    sent = " ".join(str(msg.content) for msg in model.seen[0]["messages"])
    assert ("top secret merger terms" in sent) is restricted_in
    assert model.seen[0]["contains_restricted"] is restricted_in
