"""A /tools batch builds what cannot change a gate verdict once, and keeps what
can live for every call: the department frame, the agent's department, the
bound connection, the access decision and the usage limit.

Also: the narrow context snapshot a dispatch starts from writes back exactly
what a deep copy of the whole context would, in every dispatch path."""

from __future__ import annotations

import asyncio
import base64
import copy
import gc
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select, text, update

from tests.data_rights.rights import NOBODY_ASKED

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x03\x00\x00\x00\x02\x08\x02\x00\x00\x00"


def _agent_token(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> str:
    from oc8.auth import get_identity_provider

    return get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )


def _open_step() -> list[dict[str, Any]]:
    """The step record a /step leaves open for the turn's tool calls."""
    return [{"_t0": time.monotonic(), "model_wait_ms": 5, "tool_wait_ms": 0}]


def _assistant_turn(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The transcript a /step leaves behind: the model's message asking for
    `calls`, which each dispatch edits in place (its pinned arguments)."""
    return [
        {"role": "user", "content": "x"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": c["id"], "name": c["name"], "arguments": dict(c["arguments"])} for c in calls
            ],
        },
    ]


async def _seed(
    db: Any,
    tenant: uuid.UUID,
    *,
    policy: dict[str, Any] | None = None,
    parallel_tool_calls: bool = False,
    vision: bool = False,
    context: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Agent + run bound to an odoo connection. Returns (agent, run, connection,
    department) ids."""
    from oc8 import models as m

    dept = m.Department(
        tenant_id=tenant,
        name="Sales",
        frame={"tools": {"odoo": policy or {"enabled": True, "read": True, "modify": True}}},
    )
    db.add(dept)
    await db.flush()
    params: dict[str, Any] = {}
    if parallel_tool_calls:
        params["parallel_tool_calls"] = True
    if vision:
        params["supports_vision"] = True
    model_config_id = None
    if params:
        model_config = m.ModelConfig(tenant_id=tenant, provider="fake", model="fake", params=params)
        db.add(model_config)
        await db.flush()
        model_config_id = model_config.id
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
        model_config_id=model_config_id,
    )
    db.add(agent)
    await db.flush()
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="odoo",
        transport="stdio",
        server_url="stdio://odoo",
        connected=True,
        config={"command": "x", "args": []},
        scopes={"read": ["search_records"], "write": ["create_record"]},
    )
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Quote",
        state="in_progress",
    )
    db.add_all([conn, task])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        context={
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_id": str(conn.id),
            # Listed: where its tools take a file is known.
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            **(context or {}),
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id, conn.id, dept.id


async def _post_tools(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    calls: list[dict[str, Any]],
    *,
    composition: Any = None,
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app() if composition is None else create_app(runtime_composition=composition)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tools",
                json={"calls": calls},
                headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
            )
            assert r.status_code == 200, r.text
            return dict(r.json())


async def _post_tool(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    call: dict[str, Any],
    *,
    composition: Any = None,
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app() if composition is None else create_app(runtime_composition=composition)
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tool",
                json=call,
                headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
            )
            assert r.status_code == 200, r.text
            return dict(r.json())


def _read(call_id: str, model: str) -> dict[str, Any]:
    return {"id": call_id, "name": "search_records", "arguments": {"model": model}}


def _write(call_id: str, model: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": "create_record",
        "arguments": {"model": model, "values": {"name": "x"}},
    }


# ---------------------------------------------------------- statement count


class _Bridge:
    """A bridge behind the real pool: answers at once."""

    def __init__(self, *a: Any, **kw: Any) -> None:
        self.tools: list[Any] = []

    async def __aenter__(self) -> _Bridge:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def ping(self) -> None:
        return None

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        return f"ok:{tool}:{arguments.get('model', '')}"


@pytest.fixture
async def real_pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    from oc8.agent import mcp_pool

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    await mcp_pool.close_all()
    yield mcp_pool
    await mcp_pool.close_all()


#: SQL statements per call of a sequential three-read /tools batch (the most
#: of calls 2 and 3), measured on the code before the batch context (c7e132f7):
#: one `before_cursor_execute` count from the end of one dispatch to the end
#: of the next, so it holds the loop's reload of the run and everything the
#: dispatch itself ran, with cycle collection off. It printed [19, 19],
#: alone and after tests/api/test_internal_agent.py alike. A failure lists
#: the statements of calls 2 and 3.
BEFORE = 19
#: The same, measured once the batch context was in: the exact ceiling. It
#: printed [17, 17]: the skills' four reads are gone, and the live reload
#: of the agent with its department and of the bound connection (two
#: statements that read past the identity map) is in. The mark of the
#: agent's skill assignments rides in the first of them (fix round 1).
AFTER = 17
#: What the data rights check adds to a call of a run nobody asked for: one
#: savepoint, so that an error in the check blocks the call and not the run.
DATA_CHECK = 2
#: What the call's live event adds: published after the commit, so on a session
#: of its own, it asks every time what the run has read (`realtime.audience.
#: content_reach`), as another process may have noted something just now.
LIVE_EVENT = 3


@pytest.mark.asyncio
async def test_a_tools_batch_runs_fewer_statements_per_call(
    app_session: object, real_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        # No parallel caps: every read takes the sequential path.
        agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant)

    statements: list[str] = []

    def _count(_conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        statements.append(" ".join(statement.split())[:80])

    ends: list[int] = []
    real_dispatch = internal_agent._dispatch_one_tool

    async def dispatch(**kwargs: Any) -> Any:
        result = await real_dispatch(**kwargs)
        ends.append(len(statements))
        return result

    monkeypatch.setattr(internal_agent, "_dispatch_one_tool", dispatch)
    event.listen(Engine, "before_cursor_execute", _count)
    # The session's identity map holds its rows weakly: a cycle collection
    # between two calls would drop one and cost a statement to load it
    # again, depending on what ran before. Without it the count is exact.
    gc.disable()
    try:
        body = await _post_tools(
            tenant,
            agent_id,
            run_id,
            [_read("c1", "crm.lead"), _read("c2", "res.partner"), _read("c3", "sale.order")],
        )
    finally:
        gc.enable()
        event.remove(Engine, "before_cursor_execute", _count)

    assert [r["status"] for r in body["results"]] == ["ok"] * 3, body
    assert len(ends) == 3
    per_call = [ends[1] - ends[0], ends[2] - ends[1]]
    assert max(per_call) - DATA_CHECK - LIVE_EVENT <= AFTER < BEFORE, "\n".join(
        statements[ends[0] :]
    )


# -------------------------------------------------------- built once a batch


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True], ids=["sequential", "prefetched"])
async def test_the_batch_context_is_built_once(
    app_session: object, monkeypatch: pytest.MonkeyPatch, parallel: bool
) -> None:
    from oc8.api.v1 import internal_agent
    from oc8.guardrails import runtime as guardrail_runtime

    counts = {"skills": 0, "edition": 0, "guardrails": 0}
    real_skills = internal_agent.load_assigned_skills
    real_edition = internal_agent.edition_offer
    real_guardrails = guardrail_runtime.request_guardrail_context

    async def skills(*a: Any, **kw: Any) -> Any:
        counts["skills"] += 1
        return await real_skills(*a, **kw)

    async def edition(*a: Any, **kw: Any) -> Any:
        counts["edition"] += 1
        return await real_edition(*a, **kw)

    async def guardrails(*a: Any, **kw: Any) -> Any:
        counts["guardrails"] += 1
        return await real_guardrails(*a, **kw)

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent, "load_assigned_skills", skills)
    monkeypatch.setattr(internal_agent, "edition_offer", edition)
    monkeypatch.setattr(guardrail_runtime, "request_guardrail_context", guardrails)
    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant, parallel_tool_calls=parallel)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [_read("c1", "crm.lead"), _read("c2", "res.partner"), _read("c3", "sale.order")],
    )
    assert [r["status"] for r in body["results"]] == ["ok"] * 3, body
    assert counts == {"skills": 1, "edition": 1, "guardrails": 1}


# --------------------------------------------------- live per call, mid-batch


@pytest.mark.asyncio
async def test_a_tightened_ceiling_bites_on_the_next_call_of_the_same_batch(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, dept_id = await _seed(db, tenant)

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        if len(called) == 1:
            # The tenant switches the system off while the batch runs.
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                dept = await other.get(m.Department, dept_id)
                dept.frame = {"tools": {"odoo": {"enabled": False}}}
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    # A write first: it breaks the leading reads, so nothing is prefetched
    # and every call is decided when its turn comes.
    body = await _post_tools(
        tenant, agent_id, run_id, [_write("c1", "crm.lead"), _read("c2", "res.partner")]
    )
    assert [r["status"] for r in body["results"]] == ["ok", "denied"], body
    assert called == ["create_record"]


@pytest.mark.asyncio
async def test_moving_the_agent_to_another_department_bites_mid_batch(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant)

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        if len(called) == 1:
            # Moved to a department whose frame does not reach odoo.
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                elsewhere = m.Department(tenant_id=tenant, name="Support", frame={})
                other.add(elsewhere)
                await other.flush()
                agent = await other.get(m.Agent, agent_id)
                agent.department_id = elsewhere.id
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant, agent_id, run_id, [_write("c1", "crm.lead"), _read("c2", "res.partner")]
    )
    assert body["results"][0]["status"] == "ok", body
    assert body["results"][1]["status"] == "denied", body
    assert called == ["create_record"]


async def _keep(kwargs: dict[str, Any], name: str) -> str:
    """What a bridge returning one image named `name` renders to, through
    core's own rendering: the run the call belongs to keeps the file."""
    import mcp.types as types

    from oc8.agent.run_files import bind_run_files, render_content

    blob = base64.b64encode(PNG + b"\x00" * 64).decode()
    with bind_run_files(kwargs.get("files")):
        return await render_content(
            [
                types.EmbeddedResource(
                    type="resource",
                    resource=types.BlobResourceContents(
                        uri=f"attachment:///{name}", mime_type="image/png", blob=blob
                    ),
                )
            ]
        )


async def _run_file_names(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> list[str]:
    from oc8 import models as m

    async with app_session(tenant) as db:
        rows = (
            (
                await db.execute(
                    select(m.FileAttachment.filename).where(
                        m.FileAttachment.owner_type == "agent_run",
                        m.FileAttachment.owner_id == run_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    return sorted(rows)


@pytest.mark.asyncio
async def test_a_prefetched_reads_file_goes_when_its_result_is_denied(
    app_session: object, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both reads are prefetched together; the first fetches a file, and
    while they run the tenant switches the system off. Each is decided again
    at its turn and denied -- and the file the first one kept goes with its
    result: no later call can pin it by its name."""
    from oc8 import models as m
    from oc8.agent.run_files import RunFiles
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, dept_id = await _seed(db, tenant)

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        if kwargs.get("arguments", {}).get("model") == "crm.lead":
            output = await _keep(kwargs, "leak.png")
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                dept = await other.get(m.Department, dept_id)
                dept.frame = {"tools": {"odoo": {"enabled": False}}}
            return output
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant, agent_id, run_id, [_read("c1", "crm.lead"), _read("c2", "res.partner")]
    )
    assert [r["status"] for r in body["results"]] == ["denied", "denied"], body
    assert "leak.png" not in body["results"][0]["output"]
    assert await _run_file_names(app_session, tenant, run_id) == []
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        assert await RunFiles.of(run).find(db, "leak.png") is None


@pytest.mark.asyncio
async def test_an_elicitation_in_a_prefetch_keeps_the_reads_that_finished(
    app_session: object, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three reads prefetched; the second needs a person's answer. The first
    finished and is used as it is -- never sent a second time, its file kept
    once. The third is never dispatched (the batch stops at the question),
    so the file it fetched goes."""
    from oc8.agent.elicitation import ElicitationNeeded
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant)

    sent: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        model = kwargs.get("arguments", {}).get("model", "")
        sent.append(model)
        if model == "res.partner":
            raise ElicitationNeeded("Which company?")
        return await _keep(kwargs, f"{model}.png")

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [_read("c1", "crm.lead"), _read("c2", "res.partner"), _read("c3", "sale.order")],
    )
    assert [r["status"] for r in body["results"]] == ["ok", "waiting_for_input"], body
    assert sent.count("crm.lead") == 1, sent
    assert await _run_file_names(app_session, tenant, run_id) == ["crm.lead.png"]


def _edition_composition() -> Any:
    from oc8.agent.control_tools import ControlOutcome
    from oc8.edition.runtime import RuntimeComposition
    from oc8.edition.tools import EditionTool, EditionToolContext
    from oc8.modelrouter import NeutralTool
    from oc8.runtime.supervision_hook import NOOP_SUPERVISION_RUN_HOOK

    class _Granted:
        def has(self, capability: str) -> bool:
            return True

        def limit(self, name: str) -> int | None:
            return None

    async def granted(_t: uuid.UUID) -> _Granted:
        return _Granted()

    async def write_doc(ctx: EditionToolContext) -> ControlOutcome:
        return ControlOutcome(output="Document created.")

    return RuntimeComposition(
        NOOP_SUPERVISION_RUN_HOOK,
        edition_tools=[
            EditionTool(
                tool=NeutralTool(
                    name="create_document",
                    description="create_document",
                    parameters={"type": "object"},
                ),
                execute=write_doc,
                capability="enterprise.canvas",
                writes=True,
            )
        ],
        tenant_entitlements=granted,
    )


@pytest.mark.asyncio
async def test_a_mode_switched_mid_batch_changes_the_edition_offer(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edition offer follows the run as it is at each call: a switch to
    /plan during call 1 withdraws the writing edition tool from call 2,
    exactly as for two /tool posts."""
    from oc8.api.v1 import internal_agent

    async def to_plan(run_id: uuid.UUID, tenant: uuid.UUID) -> None:
        async with app_session(tenant) as other:  # type: ignore[operator]
            await other.execute(text("SET LOCAL lock_timeout = '5s'"))
            await other.execute(
                text(
                    "UPDATE agent_run SET context = context || "
                    "jsonb_build_object('chat_mode', 'plan') WHERE id = :id"
                ),
                {"id": run_id},
            )

    composition = _edition_composition()
    write = {"id": "c2", "name": "create_document", "arguments": {}}
    results: dict[str, dict[str, Any]] = {}
    for how in ("batch", "two_posts"):
        tenant = uuid.uuid4()
        async with app_session(tenant) as db:  # type: ignore[operator]
            agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant)
        calls: list[str] = []

        async def fake_call(
            connection_id: uuid.UUID,
            *,
            tool: str = "",
            _run: uuid.UUID = run_id,
            _tenant: uuid.UUID = tenant,
            _calls: list[str] = calls,
            **kwargs: Any,
        ) -> str:
            _calls.append(tool)
            await to_plan(_run, _tenant)
            return f"ok:{tool}"

        monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)
        if how == "batch":
            body = await _post_tools(
                tenant,
                agent_id,
                run_id,
                [_read("c1", "crm.lead"), write],
                composition=composition,
            )
            assert body["results"][0]["status"] == "ok", body
            results[how] = body["results"][1]
        else:
            first = await _post_tool(
                tenant, agent_id, run_id, _read("c1", "crm.lead"), composition=composition
            )
            assert first["status"] == "ok", first
            results[how] = await _post_tool(
                tenant, agent_id, run_id, write, composition=composition
            )
        assert calls == ["search_records"]
    assert results["batch"]["status"] == "denied", results
    assert results["batch"] == results["two_posts"]


# ------------------------------------------- memo reuse across a batch's calls


@pytest.mark.asyncio
async def test_a_usage_limit_refuses_the_second_read_of_a_batch(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import internal_agent

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(
            db,
            tenant,
            policy={
                "enabled": True,
                "read": True,
                "modify": True,
                "limits": [{"tools": ["search_records"], "max": 1}],
            },
        )

    body = await _post_tools(
        tenant, agent_id, run_id, [_read("c1", "crm.lead"), _read("c2", "res.partner")]
    )
    assert called == ["search_records"], "the second read never reached the tool"
    assert "Daily limit of 1 reached for search_records" in body["results"][1]["output"]


@pytest.mark.asyncio
async def test_a_write_after_a_read_in_one_batch_is_still_held(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.api.v1 import internal_agent

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(
            db,
            tenant,
            policy={"enabled": True, "read": True, "modify": True, "approval_actions": ["modify"]},
        )

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            _read("c1", "crm.lead"),
            {"id": "c2", "name": "create_record", "arguments": {"name": "A"}},
        ],
    )
    assert [r["status"] for r in body["results"]] == ["ok", "waiting_for_approval"], body
    assert called == ["search_records"]


async def _two_systems(db: Any, tenant: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A run on its department's two systems, odoo (older) and crm, routed by
    the run's `tool_routes` and bound to neither (the department fallback).
    Returns (agent, run, crm connection) ids."""
    from oc8 import models as m

    on = {"enabled": True, "read": True, "modify": True}
    dept = m.Department(
        tenant_id=tenant, name="Sales", frame={"tools": {"odoo": on, "crm": dict(on)}}
    )
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Nora",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    odoo = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="odoo",
        transport="stdio",
        server_url="stdio://odoo",
        connected=True,
        config={"command": "x", "args": []},
        scopes={"read": ["search_records"], "write": []},
    )
    db.add(odoo)
    await db.flush()
    crm = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="crm",
        transport="stdio",
        server_url="stdio://crm",
        connected=True,
        config={"command": "y", "args": []},
        scopes={"read": ["find_contacts"], "write": []},
    )
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Quote",
        state="in_progress",
    )
    db.add_all([crm, task])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        context={
            **NOBODY_ASKED,
            "task": "x",
            "tool_routes": {
                "search_records": ["odoo", "search_records"],
                "find_contacts": ["crm", "find_contacts"],
            },
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo", "crm"],
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id, crm.id


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["disconnected", "deleted", "retired"])
async def test_a_system_gone_mid_batch_is_not_reached_by_the_next_call(
    how: str, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batch lists the run's systems once; a call routed to one that was
    disconnected, deleted or retired by consolidation since is refused,
    never sent to it."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent
    from oc8.connections.tool_connection import RETIRED_KEY

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, crm_id = await _two_systems(db, tenant)

    reached: list[tuple[uuid.UUID, str]] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        reached.append((connection_id, tool))
        if len(reached) == 1:
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                crm = await other.get(m.McpConnection, crm_id)
                if how == "deleted":
                    await other.delete(crm)
                elif how == "retired":
                    crm.config = {**crm.config, RETIRED_KEY: str(uuid.uuid4())}
                else:
                    crm.connected = False
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [_read("c1", "crm.lead"), {"id": "c2", "name": "find_contacts", "arguments": {}}],
    )
    assert body["results"][0]["status"] == "ok", body
    assert body["results"][1]["status"] == "denied", body
    assert "You don't have access to this." in body["results"][1]["output"]
    assert [tool for _conn, tool in reached] == ["search_records"]
    assert all(conn != crm_id for conn, _tool in reached)


async def _assign_skill(db: Any, tenant: uuid.UUID, agent_id: uuid.UUID) -> str:
    """Assign the agent a skill; returns its tool name."""
    from oc8 import models as m
    from oc8.skills.runtime import load_assigned_skills

    skill = m.Skill(tenant_id=tenant, name="Quote check", description="", author="oc8 core")
    db.add(skill)
    await db.flush()
    version = m.SkillVersion(
        tenant_id=tenant,
        skill_id=skill.id,
        semver="1.0.0",
        artifact_hash=b"\x00" * 32,
        definition={
            "oc8_skill": 1,
            "id": "sk-quote",
            "version": "1.0.0",
            "instruction": "Check the quote.",
            "requires": {"tools": [], "kbs": []},
            "guardrails": [],
        },
    )
    db.add(version)
    await db.flush()
    skill.current_version_id = version.id
    db.add(
        m.SkillAssignment(
            tenant_id=tenant, agent_id=agent_id, skill_version_id=version.id, enabled=True
        )
    )
    await db.flush()
    agent = await db.get(m.Agent, agent_id)
    [loaded] = await load_assigned_skills(db, agent=agent, tenant_id=tenant)
    return loaded.tool_name


@pytest.mark.asyncio
@pytest.mark.parametrize("unassigned", [False, True], ids=["kept", "unassigned"])
async def test_a_skill_unassigned_mid_batch_is_not_callable_on_the_next_call(
    unassigned: bool, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A skill unassigned while the batch runs is no skill of the next call:
    calling its name activates nothing."""
    from sqlalchemy import delete

    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, _dept_id = await _seed(db, tenant)
        skill_tool = await _assign_skill(db, tenant, agent_id)

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        if unassigned and len(called) == 1:
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                await other.execute(
                    delete(m.SkillAssignment).where(m.SkillAssignment.agent_id == agent_id)
                )
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [_read("c1", "crm.lead"), {"id": "c2", "name": skill_tool, "arguments": {}}],
    )
    assert body["results"][0]["status"] == "ok", body
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        active = run.context.get("active_skill_ids", [])
    if unassigned:
        # No skill any more: not activated, and handled like any other name
        # the run's system may know, as a new request would handle it.
        assert active == []
        assert called == ["search_records", skill_tool]
    else:
        assert body["results"][1]["status"] == "ok", body
        assert len(active) == 1
        assert called == ["search_records"]


@pytest.mark.asyncio
@pytest.mark.parametrize("withdrawn", [False, True], ids=["kept", "withdrawn"])
async def test_a_skill_confirmation_withdrawn_mid_batch_is_not_callable_on_the_next_call(
    withdrawn: bool, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent of a department with an owner runs only the skills the owner
    confirmed (`held_skill_entries`). The confirmation withdrawn while the
    batch runs leaves the assignment in place, so the assignments' mark
    stays the same: the next call must still not reach the skill."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id, dept_id = await _seed(db, tenant)
        dept = await db.get(m.Department, dept_id)
        dept.kind = "personal"
        dept.owner_member_id = uuid.uuid4()
        dept.frame = {**dept.frame, "closed": True}
        skill_tool = await _assign_skill(db, tenant, agent_id)
        [assignment] = (
            await db.execute(
                select(m.SkillAssignment).where(m.SkillAssignment.agent_id == agent_id)
            )
        ).scalars()
        agent = await db.get(m.Agent, agent_id)
        agent.confirmed_skills = {
            str(assignment.id): [str(assignment.skill_version_id), None, "Quote check", ""]
        }

    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        if withdrawn and len(called) == 1:
            async with app_session(tenant) as other:  # type: ignore[operator]
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                await other.execute(
                    update(m.Agent).where(m.Agent.id == agent_id).values(confirmed_skills={})
                )
        return f"ok:{tool}"

    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [_read("c1", "crm.lead"), {"id": "c2", "name": skill_tool, "arguments": {}}],
    )
    assert body["results"][0]["status"] == "ok", body
    async with app_session(tenant) as db:  # type: ignore[operator]
        run = await db.get(m.AgentRun, run_id)
        active = run.context.get("active_skill_ids", [])
    if withdrawn:
        assert active == []
        assert called == ["search_records", skill_tool]
    else:
        assert body["results"][1]["status"] == "ok", body
        assert len(active) == 1
        assert called == ["search_records"]


# ------------------------------------------------- scenarios of one dispatch


def _shown(path: str) -> dict[str, Any]:
    return {
        "images": [
            {
                "path": path,
                "content_type": "image/png",
                "data_b64": base64.b64encode(PNG + b"\x00" * 64).decode(),
            }
        ],
        "errors": [],
    }


CREATE = {"name": "A"}


def _scenario(name: str) -> dict[str, Any]:
    """One dispatch path: how the run is seeded, the batches posted (one
    after another), and how the tool answers."""
    read = [_read("c1", "crm.lead")]
    write = [
        {
            "id": "c1",
            "name": "create_record",
            "arguments": {**CREATE, "justification": "the customer asked"},
        }
    ]
    held = {"enabled": True, "read": True, "modify": True, "approval_actions": ["modify"]}
    plain: dict[str, Any] = {"policy": None, "batches": [read], "answer": "ok", "seed": {}}
    scenarios: dict[str, dict[str, Any]] = {
        "allowed_read": plain,
        "held_write": {**plain, "policy": held, "batches": [write]},
        "elicitation": {**plain, "answer": "elicit"},
        "frame_denial": {
            **plain,
            "policy": {"enabled": True, "read": True, "modify": False},
            "batches": [write],
        },
        "control_remember": {
            **plain,
            "batches": [
                [
                    {
                        "id": "c1",
                        "name": "memory_write",
                        "arguments": {"tier": "agent", "content": "Pays by invoice."},
                    }
                ]
            ],
        },
        "spill": {**plain, "answer": "x" * 20_000},
        "viewed_image": {
            **plain,
            "seed": {"vision": True},
            "batches": [
                [
                    {
                        "id": "c1",
                        "name": "view_images",
                        "arguments": {"paths": ["/workspace/tmp/s1.png"]},
                        "local_result": _shown("/workspace/tmp/s1.png"),
                    }
                ]
            ],
        },
        "usage_limit_refusal": {
            **plain,
            "policy": {
                "enabled": True,
                "read": True,
                "modify": True,
                "limits": [{"tools": ["search_records"], "max": 0}],
            },
        },
        "usage_limit_hold": {
            **plain,
            "policy": {**held, "limits": [{"tools": ["create_record"], "max": 0}]},
            "batches": [write],
        },
        # Held, then approved, then the same call again: it runs.
        "approval_resume": {**plain, "policy": held, "batches": [write, write]},
    }
    return scenarios[name]


SCENARIOS = [
    "allowed_read",
    "held_write",
    "elicitation",
    "frame_denial",
    "control_remember",
    "spill",
    "viewed_image",
    "usage_limit_refusal",
    "usage_limit_hold",
    "approval_resume",
]


async def _approve_the_held_call(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> None:
    """What an operator's approval leaves on the run for its resume."""
    from oc8 import models as m
    from oc8.agent.harness.calls import call_sig
    from oc8.modelrouter import ToolCall

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": call_sig(ToolCall(id="c1", name="create_record", arguments=CREATE)),
                    "tool": "create_record",
                    "arguments": CREATE,
                    "decision": "approve",
                }
            ],
        }


async def _run_scenario(
    name: str, app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[list[str]], list[tuple[str, str]], list[str]]:
    """Run scenario `name`: the statuses of each batch, every audited
    tool.call verdict (action, decision), and the tools the calls reached."""
    from oc8.agent.elicitation import ElicitationNeeded
    from oc8.api.v1 import internal_agent

    spec = _scenario(name)
    audited: list[tuple[str, str]] = []
    reached: list[str] = []
    real_append = internal_agent.append_event

    async def append_event(db: Any, **kw: Any) -> Any:
        if str(kw.get("action", "")).startswith("tool.call:"):
            audited.append((kw["action"], kw["decision"]))
        return await real_append(db, **kw)

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        reached.append(tool)
        # Long enough that the open step's tool wait grows.
        await asyncio.sleep(0.01)
        if spec["answer"] == "elicit":
            raise ElicitationNeeded("Which company?")
        return str(spec["answer"])

    monkeypatch.setattr(internal_agent, "append_event", append_event)
    monkeypatch.setattr(internal_agent.mcp_pool, "call", fake_call)

    tenant = uuid.uuid4()
    first_batch = spec["batches"][0]
    async with app_session(tenant) as db:
        agent_id, run_id, _conn_id, _dept_id = await _seed(
            db,
            tenant,
            policy=spec["policy"],
            vision=bool(spec["seed"].get("vision")),
            context={
                **spec["seed"],
                "transcript": _assistant_turn(first_batch),
                "stepTimings": _open_step(),
            },
        )
    statuses: list[list[str]] = []
    for i, batch in enumerate(spec["batches"]):
        if i > 0:
            await _approve_the_held_call(app_session, tenant, run_id)
        body = await _post_tools(tenant, agent_id, run_id, batch)
        statuses.append([r["status"] for r in body["results"]])
    return statuses, audited, reached


#: Each scenario's statuses, audited verdicts and reached tools, recorded on the code before
#: the batch context. The batch context must not change one of them.
VERDICTS: dict[str, tuple[list[list[str]], list[tuple[str, str]], list[str]]] = {
    "allowed_read": ([["ok"]], [("tool.call:search_records", "allow")], ["search_records"]),
    "held_write": (
        [["waiting_for_approval"]],
        [("tool.call:create_record", "require_approval")],
        [],
    ),
    "elicitation": (
        [["waiting_for_input"]],
        [("tool.call:search_records", "allow")],
        ["search_records"],
    ),
    "frame_denial": ([["denied"]], [("tool.call:create_record", "deny")], []),
    "control_remember": ([["ok"]], [("tool.call:memory_write", "allow")], []),
    "spill": ([["ok"]], [("tool.call:search_records", "allow")], ["search_records"]),
    "viewed_image": ([["ok"]], [("tool.call:view_images", "allow")], []),
    # Refused by the usage limit: answered, never sent.
    "usage_limit_refusal": ([["ok"]], [("tool.call:search_records", "allow")], []),
    "usage_limit_hold": ([["denied"]], [("tool.call:create_record", "deny")], []),
    "approval_resume": (
        [["waiting_for_approval"], ["ok"]],
        [
            ("tool.call:create_record", "require_approval"),
            ("tool.call:create_record", "allow"),
        ],
        ["create_record"],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_gate_verdicts_are_those_recorded_before_the_batch_context(
    scenario: str, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = await _run_scenario(scenario, app_session, monkeypatch)
    assert got == VERDICTS[scenario]


def _patch(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """What `write_back_context` writes for `before` -> `after`."""
    changed = {k: v for k, v in after.items() if k not in before or before[k] != v}
    removed = sorted(k for k in before if k not in after)
    return changed, removed


def _spy_on_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[Any, Any]]:
    """Wrap `_context_snapshot` to keep a deep copy taken at the same moment,
    and `write_back_context` to compute the patch from both. Returns the
    (narrow, deep) patch pairs, one per write-back."""
    from oc8.api.v1 import internal_agent

    deep: dict[int, dict[str, Any]] = {}
    pairs: list[tuple[Any, Any]] = []
    real_snapshot: Callable[..., dict[str, Any]] = internal_agent._context_snapshot
    real_write_back = internal_agent.write_back_context

    def snapshot(ctx: Any) -> dict[str, Any]:
        narrow = real_snapshot(ctx)
        deep[id(narrow)] = copy.deepcopy(dict(ctx))
        return narrow

    async def write_back(db: Any, run: Any, *, before: Any, after: Any) -> Any:
        assert id(before) in deep, "the write-back starts from the narrow snapshot"
        pairs.append((_patch(before, after), _patch(deep[id(before)], after)))
        return await real_write_back(db, run, before=before, after=after)

    monkeypatch.setattr(internal_agent, "_context_snapshot", snapshot)
    monkeypatch.setattr(internal_agent, "write_back_context", write_back)
    return pairs


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_the_narrow_snapshot_writes_back_what_a_deep_copy_would(
    scenario: str, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    pairs = _spy_on_snapshots(monkeypatch)
    got = await _run_scenario(scenario, app_session, monkeypatch)
    assert got == VERDICTS[scenario]
    assert pairs, "every scenario writes its context back"
    for narrow, deep in pairs:
        assert narrow == deep


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["stepTimings", "transcript"])
async def test_a_key_edited_in_place_and_left_out_of_the_set_loses_its_change(
    key: str, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each key of `_EDITED_IN_PLACE` is there for a reason: without it, a
    held call's dispatch edits the stored value in place, the shallow
    snapshot shares the edit, and the write-back drops the change (the open
    step stays open; the justification stays in the stored arguments)."""
    from oc8.api.v1 import internal_agent

    assert key in internal_agent._EDITED_IN_PLACE
    monkeypatch.setattr(internal_agent, "_EDITED_IN_PLACE", internal_agent._EDITED_IN_PLACE - {key})
    pairs = _spy_on_snapshots(monkeypatch)
    await _run_scenario("held_write", app_session, monkeypatch)
    assert pairs
    assert any(key in deep[0] and key not in narrow[0] for narrow, deep in pairs)
