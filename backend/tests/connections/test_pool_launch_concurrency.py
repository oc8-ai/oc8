"""`pool_launch` carries the capa's declared `concurrent_calls` to the pool --
for a connection that starts the server the capa ships, not for another one."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from pathlib import Path
from typing import Any

import pytest

import oc8.main  # noqa: F401  -- settles the import order runtime_env needs
from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.capas.discovery import discover_plugins, find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.capas.materialise import _refresh_declared_seams, launch_of
from oc8.connections import runtime_env
from oc8.connections.runtime_env import McpLaunchEnv, pool_launch
from tests.agents.test_mcp_pool import _FakeSession

CAPAS = str(Path(__file__).resolve().parents[3] / "capas")
OLD_ODOO = {"command": "uv", "args": ["tool", "run", "mcp-server-odoo==0.9.0"]}


def _conn(config: dict[str, object]) -> m.McpConnection:
    return m.McpConnection(
        tenant_id=uuid.uuid4(),
        name="slack",
        transport="stdio",
        server_url="stdio://slack",
        config=config,
    )


def test_a_connection_without_a_declaration_runs_one_call_per_session() -> None:
    pool = pool_launch(_conn({"command": "x"}), McpLaunchEnv({}, reusable=True))
    assert pool["concurrent_calls"] == 1


def test_the_declared_concurrent_calls_reach_the_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    declared = ToolPackConnection(
        key="primary", name="slack", server_url="stdio://slack", concurrent_calls=4
    )
    seen: list[tuple[str, str]] = []

    def resolve(plugin: str, key: str) -> ToolPackConnection:
        seen.append((plugin, key))
        return declared

    monkeypatch.setattr(runtime_env, "resolve_tool_pack_connection", resolve)
    conn = _conn({"command": "x", "_plugin_name": "slack", "_connection_key": "primary"})
    pool = pool_launch(conn, McpLaunchEnv({}, reusable=True))
    assert pool["concurrent_calls"] == 4
    assert seen == [("slack", "primary")]


def test_concurrent_calls_is_bounded_in_the_manifest() -> None:
    with pytest.raises(ValueError):
        ToolPackConnection(key="k", name="n", server_url="stdio://n", concurrent_calls=17)
    with pytest.raises(ValueError):
        ToolPackConnection(key="k", name="n", server_url="stdio://n", concurrent_calls=0)


def test_the_tenant_reaches_the_pool_for_its_session_cap() -> None:
    conn = _conn({"command": "x"})
    assert pool_launch(conn, McpLaunchEnv({}, reusable=True))["tenant_id"] == conn.tenant_id


def _calls(
    monkeypatch: pytest.MonkeyPatch,
    declared: ToolPackConnection,
    config: dict[str, Any],
    *,
    transport: str = "stdio",
) -> int:
    monkeypatch.setattr(runtime_env, "resolve_tool_pack_connection", lambda *_: declared)
    conn = _conn(config)
    conn.transport = transport
    calls = pool_launch(conn, McpLaunchEnv({}, reusable=True))["concurrent_calls"]
    assert isinstance(calls, int)
    return calls


def _odoo() -> ToolPackConnection:
    found = find_plugin("odoo_mcp", [CAPAS])
    assert found is not None and found.manifest is not None, found and found.error
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    return pack.connections[0]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"command": "python", "args": ["-m", "mcp_bridge"]}, 4),
        ({"command": "uv", "args": ["tool", "run", "mcp-server-odoo"]}, 1),
        (OLD_ODOO, 1),
        ({"command": "/opt/own/odoo", "args": ["--fast"]}, 1),
        ({"command": "/opt/own/odoo"}, 1),
    ],
    ids=["declared", "shipped unpinned", "shipped pinned", "by hand", "by hand without args"],
)
def test_the_declaration_holds_for_the_shipped_server_only(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], expected: int
) -> None:
    """The number was checked for the server the capa ships. Another one, such
    as a bridge an older version launched, may take one call at a time only."""
    assert _calls(monkeypatch, _odoo(), config) == expected


@pytest.mark.parametrize("transport", ["http", "manual_http"])
def test_a_server_that_is_not_launched_keeps_its_declaration(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    declared = ToolPackConnection(
        key="primary",
        name="remote",
        server_url="https://mcp.example",
        transport=transport,
        concurrent_calls=4,
        config={"command": "", "args": []},
    )
    config = {"command": "left-over", "args": ["x"]}
    assert _calls(monkeypatch, declared, config, transport=transport) == 4


def test_a_setup_form_writes_the_launch_its_declaration_is_for() -> None:
    """Or connections set up through the form would lose their parallel calls."""
    checked = []
    for found in discover_plugins([CAPAS]):
        if found.manifest is None:
            continue
        manifest = parse_manifest(found.manifest)
        if manifest.tool_pack is None or manifest.setup is None or manifest.setup.mcp is None:
            continue
        mcp = manifest.setup.mcp
        for conn in manifest.tool_pack.connections:
            if conn.key == mcp.connection_key and conn.concurrent_calls > 1:
                written = launch_of({"command": mcp.command, "args": mcp.args})
                assert written == launch_of(conn.config) is not None, found.plugin_id
                checked.append(found.plugin_id)
    assert "odoo_mcp" in checked


@pytest.mark.asyncio
async def test_calls_run_side_by_side_once_the_update_moved_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The moved launch is another pool key, so no session or limit of the old
    bridge is carried over; the old session is retired."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeSession)
    limits = mcp_pool.PoolLimits(per_key=5, idle=dt.timedelta(minutes=5), cap=64, limit_initial=4)
    monkeypatch.setattr(mcp_pool, "_limits", lambda: limits)
    monkeypatch.setattr(runtime_env, "resolve_tool_pack_connection", lambda *_: _odoo())
    await mcp_pool.close_all()
    conn = _conn({**OLD_ODOO, "_plugin_name": "odoo_mcp", "_connection_key": "primary"})
    conn.id = uuid.uuid4()

    async def four() -> tuple[int, int]:
        """Sessions opened for four calls, and the most one of them ran at once."""
        _FakeSession.opened = _FakeSession.max_inflight = 0
        env = dict(conn.config.get("env") or {})
        launch = pool_launch(conn, McpLaunchEnv(env, reusable=True))
        await asyncio.gather(
            *(
                mcp_pool.call(conn.id, tool="t", arguments={"delay": 0.05}, **launch)
                for _ in range(4)
            )
        )
        return _FakeSession.opened, _FakeSession.max_inflight

    try:
        assert await four() == (4, 1)
        old = launch_of(OLD_ODOO)
        assert old is not None
        _refresh_declared_seams(conn, _odoo(), {old}, plugin="odoo_mcp")
        assert await four() == (1, 4)
        await mcp_pool.drain_closes()
        assert mcp_pool.live_count(conn.id) == 1
    finally:
        await mcp_pool.close_all()
