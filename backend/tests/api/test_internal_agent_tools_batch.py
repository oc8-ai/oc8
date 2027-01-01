"""Batch POST /tools: sequential dispatch, early stop on suspend, /tool compat."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from tests.data_rights.rights import NOBODY_ASKED


def _agent_token(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> str:
    from oc8.auth import get_identity_provider

    return get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )


async def _seed_mcp_run(
    db: Any,
    tenant: uuid.UUID,
    *,
    parallel_tool_calls: bool = False,
    limits: list[dict[str, Any]] | None = None,
    approval_actions: list[str] | None = None,
    oauth: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Agent + run bound to an odoo MCP connection. Returns (agent_id, run_id, conn_id).
    `oauth`: the connection's token comes from an OAuth sign-in."""
    from oc8 import models as m

    policy: dict[str, Any] = {"enabled": True, "read": True, "modify": True}
    if limits:
        policy["limits"] = limits
    if approval_actions:
        policy["approval_actions"] = approval_actions
    dept = m.Department(tenant_id=tenant, name="Sales", frame={"tools": {"odoo": policy}})
    db.add(dept)
    await db.flush()
    model_config_id = None
    if parallel_tool_calls:
        model_config = m.ModelConfig(
            tenant_id=tenant,
            provider="fake",
            model="fake",
            params={"parallel_tool_calls": True},
        )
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
    # The organisation's sign-in: one that is not stored is refused.
    signed_in = m.OAuthConnection(
        tenant_id=tenant,
        provider="microsoft",
        account_label="Ours",
        scopes=[],
        access_secret_ref="none",
        client_source="tenant",
    )
    db.add(signed_in)
    await db.flush()
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="odoo",
        transport="stdio",
        server_url="stdio://odoo",
        connected=True,
        config={"command": "x", "args": []}
        if not oauth
        else {
            "command": "x",
            "args": [],
            "secret_env": {"GRAPH_ACCESS_TOKEN": "oauth:graph_access_token"},
            "oauth_connection_id": str(signed_in.id),
        },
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
        # Listed, as a run is before it calls a tool: where its tools take a file is known.
        context={
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_id": str(conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id, conn.id


async def _post_tools(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    calls: list[dict[str, Any]],
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tools",
                json={"calls": calls},
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


async def _post_tool(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    name: str,
    arguments: dict[str, Any],
    *,
    call_id: str = "c1",
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, run_id)
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tool",
                json={"id": call_id, "name": name, "arguments": arguments},
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, (r.json() if r.content else {})


@pytest.mark.asyncio
async def test_tools_batch_returns_results_in_call_order(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    outputs: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        label = f"ok:{tool}:{kwargs.get('arguments', {}).get('model', '')}"
        outputs.append(label)
        return label

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {
                "id": "c1",
                "name": "search_records",
                "arguments": {"model": "crm.lead"},
            },
            {
                "id": "c2",
                "name": "search_records",
                "arguments": {"model": "res.partner"},
            },
        ],
    )

    assert code == 200, body
    results = body["results"]
    assert len(results) == 2
    assert all(r["status"] == "ok" for r in results)
    assert "ok:search_records:crm.lead" in results[0]["output"]
    assert "ok:search_records:res.partner" in results[1]["output"]
    assert outputs == [
        "ok:search_records:crm.lead",
        "ok:search_records:res.partner",
    ]


@pytest.mark.asyncio
async def test_tools_batch_stops_when_first_waits_for_input(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    mcp_calls = 0

    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        nonlocal mcp_calls
        mcp_calls += 1
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {
                "id": "c1",
                "name": "ask_user",
                "arguments": {"question": "Which account should I use?"},
            },
            {
                "id": "c2",
                "name": "search_records",
                "arguments": {"model": "crm.lead"},
            },
        ],
    )

    assert code == 200, body
    results = body["results"]
    assert len(results) == 1
    assert results[0]["status"] == "waiting_for_input"
    assert mcp_calls == 0


@pytest.mark.asyncio
async def test_single_tool_route_still_works(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "crm.lead"})
    assert code == 200, body
    assert body["status"] == "ok"


@pytest.mark.asyncio
async def test_parallel_reads_overlap_and_keep_call_order(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    seen = 0

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        nonlocal seen
        seen += 1
        if seen >= 2:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=1.0)
        model = kwargs.get("arguments", {}).get("model", "")
        return f"ok:{tool}:{model}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
        ],
    )

    assert code == 200, body
    results = body["results"]
    assert [r["status"] for r in results] == ["ok", "ok"]
    assert "crm.lead" in results[0]["output"]
    assert "res.partner" in results[1]["output"]
    assert seen == 2


@pytest.mark.asyncio
async def test_parallel_reads_do_not_start_a_later_write_or_a_call_after_suspend(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        order.append(tool)
        if tool == "search_records":
            await asyncio.sleep(0.05)
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
            {"id": "c3", "name": "create_record", "arguments": {"model": "crm.lead"}},
        ],
    )

    assert code == 200, body
    assert len(body["results"]) == 3
    assert order == ["search_records", "search_records", "create_record"]

    order.clear()
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "ask_user", "arguments": {"question": "Which one?"}},
            {"id": "c3", "name": "search_records", "arguments": {"model": "res.partner"}},
        ],
    )

    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok", "waiting_for_input"]
    assert order == ["search_records"]


# ------------------------------------------------------------- usage limits


@pytest.mark.asyncio
async def test_a_call_over_a_usage_limit_is_refused_by_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, limits=[{"tools": ["create_record"], "max": 1}]
        )

    first = await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"})
    second = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"name": "B"}, call_id="c2"
    )
    assert first[1]["status"] == "ok", first
    assert "Daily limit of 1 reached for create_record" in second[1]["output"]
    assert called == ["create_record"]


@pytest.mark.asyncio
async def test_a_limited_read_is_not_prefetched_by_tools(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db,
            tenant,
            parallel_tool_calls=True,
            limits=[{"tools": ["search_records"], "max": 1}],
        )

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
        ],
    )
    assert code == 200, body
    assert called == ["search_records"]
    assert "Daily limit of 1 reached for search_records" in body["results"][1]["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [TimeoutError("no answer in time"), "ERROR: the record is locked"],
    ids=["timeout", "error-result"],
)
async def test_a_call_that_reached_the_tool_keeps_its_count_by_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch, outcome: BaseException | str
) -> None:
    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, limits=[{"tools": ["create_record"], "max": 1}]
        )

    await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"})
    _code, second = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"name": "B"}, call_id="c2"
    )
    assert called == ["create_record"]
    assert "Daily limit of 1 reached for create_record" in second["output"]


@pytest.mark.asyncio
async def test_a_connection_that_could_not_be_opened_gives_the_count_back(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.agent.mcp_pool import McpSessionFailed, mark_not_reached

    attempts: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        attempts.append(tool)
        if len(attempts) == 1:
            raise mark_not_reached(McpSessionFailed("the bridge did not start"))
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, limits=[{"tools": ["create_record"], "max": 1}]
        )

    await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"})
    _code, second = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"name": "B"}, call_id="c2"
    )
    assert attempts == ["create_record", "create_record"]
    assert second["status"] == "ok", second


@pytest.mark.asyncio
async def test_an_identical_retry_at_the_limit_gets_its_first_result_back_by_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        called.append(tool)
        return "created 42"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, limits=[{"tools": ["create_record"], "max": 1}]
        )

    await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"})
    _code, again = await _post_tool(
        tenant, agent_id, run_id, "create_record", {"name": "A"}, call_id="c2"
    )
    assert called == ["create_record"]
    assert "created 42" in again["output"]
    assert "limit" not in again["output"].lower()


@pytest.mark.asyncio
async def test_a_held_call_whose_limit_is_full_is_refused_not_parked_by_tool(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select

    from oc8 import models as m

    async def fake_call(connection_id: uuid.UUID, **kwargs: Any) -> str:
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db,
            tenant,
            limits=[{"tools": ["create_record"], "max": 0}],
            approval_actions=["modify"],
        )

    _code, body = await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"})
    assert body["status"] != "waiting_for_approval", body
    assert "Daily limit of 0 reached for create_record" in body["output"]
    async with app_session(tenant) as db:  # type: ignore[operator]
        held = (await db.execute(select(m.ApprovalRequest))).scalars().all()
    assert held == []


@pytest.mark.asyncio
async def test_only_a_read_may_be_retried_when_throttled(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, tuple[bool, str]] = {}

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        seen[tool] = (kwargs["read"], kwargs["system"])
        return "ok"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    await _post_tool(tenant, agent_id, run_id, "search_records", {"model": "crm.lead"})
    await _post_tool(tenant, agent_id, run_id, "create_record", {"name": "A"}, call_id="c2")
    assert seen == {
        "search_records": (True, "odoo"),
        "create_record": (False, "odoo"),
    }


# ------------------------------------------- leading reads on the real pool


class _SlowBridge:
    """A bridge behind the real pool. A call takes `arguments["delay"]`
    seconds (else 10 ms); the class counts handshakes and the most calls in
    flight at once across all its sessions."""

    opened = 0
    inflight = 0
    max_inflight = 0
    #: When the first call started and the last one ended (monotonic).
    first_start: float | None = None
    last_end: float | None = None

    def __init__(self, *a: Any, **kw: Any) -> None:
        self.tools: list[Any] = []

    async def __aenter__(self) -> _SlowBridge:
        _SlowBridge.opened += 1  # one count for every kind of bridge below
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def ping(self) -> None:
        return None

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        import time

        cls = _SlowBridge
        cls.inflight += 1
        cls.max_inflight = max(cls.max_inflight, cls.inflight)
        if cls.first_start is None:
            cls.first_start = time.monotonic()
        try:
            await asyncio.sleep(float(arguments.get("delay", 0.01)))
        finally:
            cls.inflight -= 1
            cls.last_end = time.monotonic()
        return f"ok:{tool}"


@pytest.fixture
async def slow_pool(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The real pool over `_SlowBridge`: five sessions per key, the
    adaptive limit starting at three."""
    import datetime as dt

    from oc8.agent import mcp_pool

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _SlowBridge)
    monkeypatch.setattr(
        mcp_pool,
        "_limits",
        lambda: mcp_pool.PoolLimits(
            per_key=5, idle=dt.timedelta(minutes=5), cap=64, limit_initial=3
        ),
    )
    _SlowBridge.opened = _SlowBridge.inflight = _SlowBridge.max_inflight = 0
    _SlowBridge.first_start = _SlowBridge.last_end = None
    await mcp_pool.close_all()
    yield mcp_pool
    await mcp_pool.close_all()


def _reads(*models: str, delay: float = 0.2) -> list[dict[str, Any]]:
    return [
        {
            "id": f"c{i}",
            "name": "search_records",
            "arguments": {"model": model, "delay": delay},
        }
        for i, model in enumerate(models, start=1)
    ]


@pytest.mark.asyncio
async def test_three_parallel_reads_overlap_in_the_pool(
    app_session: object, slow_pool: Any
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    code, body = await _post_tools(
        tenant, agent_id, run_id, _reads("crm.lead", "res.partner", "sale.order")
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 3
    assert _SlowBridge.max_inflight == 3, "all three ran at once"
    assert _SlowBridge.opened == 3, "each on a session of its own (one call per session)"
    assert _SlowBridge.first_start is not None and _SlowBridge.last_end is not None
    span = _SlowBridge.last_end - _SlowBridge.first_start
    assert span < 0.45, f"three 0.2 s calls took {span:.2f}s, not 0.6 s one after another"


@pytest.mark.asyncio
async def test_the_adaptive_limit_governs_how_many_reads_run_at_once(
    app_session: object, slow_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as dt

    monkeypatch.setattr(
        slow_pool,
        "_limits",
        lambda: slow_pool.PoolLimits(per_key=5, idle=dt.timedelta(minutes=5), cap=64),
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    code, body = await _post_tools(
        tenant, agent_id, run_id, _reads("crm.lead", "res.partner", "sale.order", delay=0.1)
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 3
    assert _SlowBridge.max_inflight == 2, "the limit starts at two: the third waited"


@pytest.mark.asyncio
async def test_a_second_turn_reuses_the_three_sessions(app_session: object, slow_pool: Any) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant, parallel_tool_calls=True)

    for _turn in range(2):
        code, body = await _post_tools(
            tenant, agent_id, run_id, _reads("crm.lead", "res.partner", "sale.order")
        )
        assert code == 200, body
        assert [r["status"] for r in body["results"]] == ["ok"] * 3
    assert _SlowBridge.opened == 3


@pytest.mark.asyncio
async def test_reads_of_an_oauth_connection_are_prefetched_too(
    app_session: object, slow_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_token(*a: Any, **kw: Any) -> str:
        return "tok-1"

    monkeypatch.setattr("oc8.agent.mcp_env.get_access_token", fake_token)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(
            db, tenant, parallel_tool_calls=True, oauth=True
        )

    code, body = await _post_tools(tenant, agent_id, run_id, _reads("crm.lead", "res.partner"))
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok", "ok"]
    assert _SlowBridge.max_inflight == 2, "both reads ran at once"


class _FileBridge(_SlowBridge):
    """Each call returns one image, named by its arguments, through core's
    own rendering -- so the run the call belongs to keeps it."""

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        import base64

        import mcp.types as types

        from oc8.agent.run_files import render_content

        await super().call(tool, arguments)
        blob = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode()
        return await render_content(
            [
                types.EmbeddedResource(
                    type="resource",
                    resource=types.BlobResourceContents(
                        uri=f"attachment:///{arguments['file']}",
                        mime_type="image/png",
                        blob=blob,
                    ),
                )
            ]
        )


async def _second_run(db: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> uuid.UUID:
    """Another run of the same agent, task and connection."""
    from oc8 import models as m

    first = await db.get(m.AgentRun, run_id)
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=first.agent_id,
        task_id=first.task_id,
        state="running",
        context=dict(first.context),
    )
    db.add(run)
    await db.flush()
    return run.id


async def _files_of(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> set[str]:
    from sqlalchemy import select

    from oc8 import models as m

    async with app_session(tenant) as db:
        rows = (
            (
                await db.execute(
                    select(m.FileAttachment).where(
                        m.FileAttachment.owner_type == "agent_run",
                        m.FileAttachment.owner_id == run_id,
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.filename for row in rows}


@pytest.mark.asyncio
async def test_two_runs_on_one_lane_keep_their_own_files(
    app_session: Any, minio_url: str, slow_pool: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FileBridge)
    # One session serves both runs' calls at once.
    monkeypatch.setattr("oc8.connections.runtime_env._concurrent_calls", lambda cfg: 2)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_a, _conn_id = await _seed_mcp_run(db, tenant)
        run_b = await _second_run(db, tenant, run_a)

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:

            async def post(run_id: uuid.UUID, name: str) -> Any:
                return await c.post(
                    f"/api/v1/internal/agent/{run_id}/tool",
                    json={
                        "id": "c1",
                        "name": "search_records",
                        "arguments": {"model": "crm.lead", "file": name, "delay": 0.2},
                    },
                    headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
                )

            first, second = await asyncio.gather(post(run_a, "a.png"), post(run_b, "b.png"))
    assert first.status_code == 200 and first.json()["status"] == "ok", first.text
    assert second.status_code == 200 and second.json()["status"] == "ok", second.text
    assert _SlowBridge.opened == 1 and _SlowBridge.max_inflight == 2, "on one session at once"
    assert await _files_of(app_session, tenant, run_a) == {"a.png"}
    assert await _files_of(app_session, tenant, run_b) == {"b.png"}


@pytest.mark.asyncio
async def test_reads_overlap_on_a_model_that_declares_no_parallel_calls(
    app_session: object, slow_pool: Any
) -> None:
    """A model config without `parallel_tool_calls` -- which no shipped model
    declares -- still returned three reads in one turn. They are prefetched
    on the pool like any other leading reads: next to the warm session of
    the first turn a second one opens, instead of all three running one
    after another on it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)

    code, body = await _post_tools(tenant, agent_id, run_id, _reads("crm.lead"))
    assert code == 200, body
    assert _SlowBridge.opened == 1

    _SlowBridge.first_start = _SlowBridge.last_end = None
    code, body = await _post_tools(
        tenant, agent_id, run_id, _reads("crm.lead", "res.partner", "sale.order")
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 3
    assert _SlowBridge.opened > 1, "a second session opened next to the warm one"
    assert _SlowBridge.max_inflight > 1, "the reads ran at once"
    assert _SlowBridge.first_start is not None and _SlowBridge.last_end is not None
    span = _SlowBridge.last_end - _SlowBridge.first_start
    assert span < 0.45, f"three 0.2 s reads took {span:.2f}s, not 0.6 s one after another"


# ------------------------------- leading reads on a consolidated tenant's routes


async def _seed_consolidated_run(
    db: Any,
    tenant: uuid.UUID,
    *,
    extra_routes: dict[str, Any] | None = None,
    routes: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """The consolidated shape: odoo and crm are shared rows (no department),
    the run names no `mcp_connection_id` -- so it has no primary connection
    -- and reaches both through its pinned `mcp_connection_ids` and its
    `tool_routes` only. Returns (agent, run) ids."""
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
        department_id=None,
        name="odoo",
        transport="stdio",
        server_url="stdio://odoo",
        connected=True,
        config={"command": "x", "args": []},
        scopes={"read": ["search_records", "get_record", "lookup"], "write": ["create_record"]},
    )
    crm = m.McpConnection(
        tenant_id=tenant,
        department_id=None,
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
    db.add_all([odoo, crm, task])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        context={
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_ids": [str(odoo.id), str(crm.id)],
            "tool_routes": routes
            if routes is not None
            else {
                "search_records": ["odoo", "search_records"],
                "find_contacts": ["crm", "find_contacts"],
                **(extra_routes or {}),
            },
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo", "crm"],
        },
    )
    db.add(run)
    await db.flush()
    return agent.id, run.id


@pytest.mark.asyncio
async def test_three_reads_on_a_routed_connection_overlap_in_the_pool(
    app_session: object, slow_pool: Any
) -> None:
    """A consolidated tenant's run has no primary connection; its reads are
    routed. They are prefetched on the routed system like any other."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant)

    code, body = await _post_tools(
        tenant, agent_id, run_id, _reads("crm.lead", "res.partner", "sale.order")
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 3, body
    assert _SlowBridge.max_inflight == 3, "all three ran at once"
    assert _SlowBridge.opened == 3, "each on a session of its own"
    assert _SlowBridge.first_start is not None and _SlowBridge.last_end is not None
    span = _SlowBridge.last_end - _SlowBridge.first_start
    assert span < 0.45, f"three 0.2 s reads took {span:.2f}s, not 0.6 s one after another"


@pytest.mark.asyncio
async def test_a_routed_prefetch_stops_where_the_calls_change_system(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """odoo, crm, odoo: only the first read is on the batch's system before
    another system's call, so nothing is prefetched -- every call runs at
    its turn, on its own system."""
    started: list[str] = []
    running = 0
    most = 0

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        nonlocal running, most
        started.append(tool)
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
            {"id": "c3", "name": "find_contacts", "arguments": {}},
            {"id": "c4", "name": "search_records", "arguments": {"model": "sale.order"}},
        ],
    )
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 4, body
    # c1 and c2 ran together; the crm call and the read after it at their turns.
    assert started == ["search_records", "search_records", "find_contacts", "search_records"]
    assert most == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["disconnected", "deleted"])
async def test_nothing_is_prefetched_on_a_routed_connection_gone_since_listing(
    how: str, app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The routed system was disconnected or deleted after the batch listed
    it: no read is sent to it ahead of its turn, and each is refused there."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    reached: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        reached.append(tool)
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant)

    real_reachable = internal_agent._ToolsBatch.still_reachable

    async def gone_after_listing(self: Any, db: Any, conn: Any) -> bool:
        row = await db.get(m.McpConnection, conn.id)
        if row is not None and row.name == "odoo":
            if how == "deleted":
                await db.delete(row)
            else:
                row.connected = False
            await db.flush()
        return await real_reachable(self, db, conn)

    monkeypatch.setattr(internal_agent._ToolsBatch, "still_reachable", gone_after_listing)

    code, body = await _post_tools(tenant, agent_id, run_id, _reads("crm.lead", "res.partner"))
    assert code == 200, body
    assert reached == []
    assert [r["status"] for r in body["results"]] == ["denied", "denied"], body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advertised", "routes"),
    [
        ("get_record", {}),
        ("get_record", {"get_record": ["odoo"]}),
        ("get_record", {"get_record": "odoo"}),
        ("lookup", {"lookup": ["odoo", "search_records"]}),
    ],
    ids=["no-route", "malformed-short", "malformed-type", "renamed"],
)
async def test_a_routed_prefetch_sends_only_what_dispatch_would_send(
    advertised: str,
    routes: dict[str, Any],
    app_session: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a routed first read, a call whose own route is missing,
    malformed or renames the tool resolves differently at dispatch. It is
    never prefetched on the first call's system: what reaches a server is
    only ever what its dispatch would send, under the name it would send."""
    sent: list[tuple[str, str]] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        sent.append((tool, kwargs.get("arguments", {}).get("model", "")))
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant, extra_routes=routes)

    code, body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
            {"id": "c3", "name": advertised, "arguments": {"model": "sale.order"}},
        ],
    )
    third = [tool for tool, model in sent if model == "sale.order"]
    if advertised == "lookup":
        # Dispatch routes it: it runs once, under its real name.
        assert code == 200, body
        assert third == ["search_records"], sent
    else:
        # Dispatch finds no system for it (the batch answers 409): it never
        # reaches one, not even ahead of its turn.
        assert third == [], sent
    assert sorted(model for _tool, model in sent if model != "sale.order") == [
        "crm.lead",
        "res.partner",
    ]


#: `tool_routing.build_routes` qualifies a name two systems share: the
#: advertised `odoo__search_records` runs as odoo's `search_records`, and a
#: bare `search_records` has no route at all.
_QUALIFIED = {
    "odoo__search_records": ["odoo", "search_records"],
    "crm__search_records": ["crm", "search_records"],
}


@pytest.mark.asyncio
async def test_a_bare_name_after_a_qualified_read_is_never_prefetched(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bare `search_records` is a read by odoo's scopes, but no route
    names it: dispatch answers it with a 409, so odoo must never see it."""
    sent: list[tuple[str, str]] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        sent.append((tool, kwargs.get("arguments", {}).get("model", "")))
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant, routes=_QUALIFIED)

    await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "odoo__search_records", "arguments": {"model": "crm.lead"}},
            {"id": "c2", "name": "search_records", "arguments": {"model": "res.partner"}},
        ],
    )
    assert sent == [("search_records", "crm.lead")], "the bridge saw exactly one call"


@pytest.mark.asyncio
async def test_qualified_reads_are_prefetched_under_the_name_dispatch_sends(
    app_session: object, slow_pool: Any
) -> None:
    """Three `odoo__search_records` reads run at once, each sent to odoo as
    `search_records` -- the name its dispatch would send."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant, routes=_QUALIFIED)

    calls = [
        {"id": f"c{i}", "name": "odoo__search_records", "arguments": {"model": m, "delay": 0.2}}
        for i, m in enumerate(("crm.lead", "res.partner", "sale.order"), start=1)
    ]
    code, body = await _post_tools(tenant, agent_id, run_id, calls)
    assert code == 200, body
    assert [r["status"] for r in body["results"]] == ["ok"] * 3, body
    assert all("ok:search_records" in r["output"] for r in body["results"]), body
    assert _SlowBridge.max_inflight == 3, "all three ran at once"


@pytest.mark.asyncio
async def test_a_legacy_routed_read_on_a_row_gone_since_listing_is_not_prefetched(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's primary connection is also reached through a qualified
    route. The row is disconnected after the batch listed it: dispatch
    refuses the routed call, so the prefetch must not send it either."""
    from oc8 import models as m
    from oc8.api.v1 import internal_agent

    sent: list[str] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        sent.append(tool)
        return f"ok:{tool}"

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id, _conn_id = await _seed_mcp_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        run.context = {
            **run.context,
            "tool_routes": {"odoo__search_records": ["odoo", "search_records"]},
        }

    real_reachable = internal_agent._ToolsBatch.still_reachable

    async def gone_after_listing(self: Any, db: Any, conn: Any) -> bool:
        row = await db.get(m.McpConnection, conn.id)
        if row is not None:
            row.connected = False
            await db.flush()
        return await real_reachable(self, db, conn)

    monkeypatch.setattr(internal_agent._ToolsBatch, "still_reachable", gone_after_listing)

    calls = [
        {"id": f"c{i}", "name": "odoo__search_records", "arguments": {"model": m_}}
        for i, m_ in enumerate(("crm.lead", "res.partner"), start=1)
    ]
    code, body = await _post_tools(tenant, agent_id, run_id, calls)
    assert code == 200, body
    assert sent == []
    assert [r["status"] for r in body["results"]] == ["denied", "denied"], body


@pytest.mark.asyncio
async def test_the_prefetch_decides_with_the_runs_pinned_narrowing(
    app_session: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prefetch hands the access decision exactly what dispatch hands
    it: the narrowing and team-lead flag of the version the run is pinned
    to, never the live agent row's -- an operator's draft must not decide
    a read that reaches the far system ahead of its turn."""
    from oc8.api.v1 import internal_agent

    pinned_narrowing = {"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}}
    seen: list[tuple[str, Any, Any]] = []

    async def fake_call(connection_id: uuid.UUID, *, tool: str = "", **kwargs: Any) -> str:
        return f"ok:{tool}"

    real_resolve = internal_agent.resolve_version
    real_authorize = internal_agent._authorize

    async def pinned(db: Any, run: Any, agent: Any) -> dict[str, Any]:
        payload = dict(await real_resolve(db, run, agent))
        payload["narrowing"] = pinned_narrowing
        payload["is_team_lead"] = True
        return payload

    def spy(agent: Any, tc: Any, **kwargs: Any) -> Any:
        seen.append((tc.name, kwargs.get("narrowing"), kwargs.get("is_team_lead")))
        return real_authorize(agent, tc, **kwargs)

    monkeypatch.setattr("oc8.api.v1.internal_agent.mcp_pool.call", fake_call)
    monkeypatch.setattr(internal_agent, "resolve_version", pinned)
    monkeypatch.setattr(internal_agent, "_authorize", spy)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:  # type: ignore[operator]
        agent_id, run_id = await _seed_consolidated_run(db, tenant)

    code, body = await _post_tools(tenant, agent_id, run_id, _reads("crm.lead", "res.partner"))
    assert code == 200, body
    # Two decided in the prefetch, two again at dispatch: all alike.
    assert len(seen) == 4, seen
    assert all(n == pinned_narrowing and lead is True for _t, n, lead in seen), seen
