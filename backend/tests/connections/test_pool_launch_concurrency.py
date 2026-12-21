"""`pool_launch` carries the capa's declared `concurrent_calls` to the pool."""

from __future__ import annotations

import uuid

import pytest

import oc8.main  # noqa: F401  -- settles the import order runtime_env needs
from oc8 import models as m
from oc8.capas.manifest import ToolPackConnection
from oc8.connections import runtime_env
from oc8.connections.runtime_env import McpLaunchEnv, pool_launch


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
