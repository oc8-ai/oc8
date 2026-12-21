"""An update of a tool pack that changes how its bridge is launched reaches
the connections already installed -- but only those still launched the way
an earlier version of the same capa shipped. A launch an operator set by
hand is theirs, and an update never touches it; nor a connection of another
capa, or one an operator made, that merely shares the name.

Odoo is the case that needed it: 1.12.0 launched the unpinned
`uv tool run mcp-server-odoo`, which resolved the package on every spawn.
Without this, every tenant that installed Odoo before the pin would keep
the unpinned launch however often the capa was updated.
"""

from __future__ import annotations

import tomllib
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.capas.manifest import ToolPackConnection
from oc8.capas.materialise import _refresh_declared_seams
from tests.capas.deferred_capa import reset, use_capas_path
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers

NAME = "launch_demo"
OLD = ["tool", "run", "demo-mcp"]
NEW = ["tool", "run", "demo-mcp==1.0.0"]
CAPAS = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture
def capas_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    use_capas_path(tmp_path, monkeypatch)
    yield tmp_path
    reset()


def _write(root: Path, *, version: str, args: list[str]) -> None:
    folder = root / NAME
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.toml").write_text(
        "\n".join(
            [
                "[plugin]",
                f'name = "{NAME}"',
                f'version = "{version}"',
                'type = "tool_pack"',
                'trust = "first_party"',
                'summary = "Test fixture: a tool pack whose launch changes"',
                'permissions = ["mcp:connect"]',
                "",
            ]
        )
    )
    quoted = ", ".join(f'"{a}"' for a in args)
    (folder / "tool_pack.toml").write_text(
        "\n".join(
            [
                "[[connections]]",
                'key = "primary"',
                'name = "demo"',
                'transport = "stdio"',
                'server_url = ""',
                "",
                "[connections.config]",
                'command = "uv"',
                f"args = [{quoted}]",
                "",
            ]
        )
    )
    invalidate_discovery_cache()


async def _install(client, admin) -> None:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/capas/install-from-disk", json={"pluginId": NAME}, headers=admin)
    assert r.status_code == 201, r.text


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[m.McpConnection]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.McpConnection)
                    .where(m.McpConnection.name == "demo")
                    .order_by(m.McpConnection.created_at)
                )
            )
            .scalars()
            .all()
        )


def _row(tenant: uuid.UUID, config: dict[str, object]) -> m.McpConnection:
    return m.McpConnection(
        tenant_id=tenant,
        name="demo",
        server_url="",
        transport="stdio",
        scopes=[],
        config=config,
        connected=False,
        health={},
    )


@pytest.mark.asyncio
async def test_an_update_moves_only_its_own_rows_still_on_a_shipped_launch(
    app_session: AppSessionFactory, capas_root: Path
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    _write(capas_root, version="1.0.0", args=OLD)
    async with api() as c:
        await _install(c, admin)
        (shipped,) = await _rows(app_session, tenant)
        assert shipped.config["args"] == OLD
        async with app_session(tenant) as db:
            db.add_all(
                [
                    # Its own row, whose launch an operator chose by hand.
                    _row(
                        tenant,
                        {**shipped.config, "command": "/opt/own/demo-mcp", "args": ["--fast"]},
                    ),
                    # Another capa's connection of the same name, still on
                    # the very launch this capa shipped.
                    _row(
                        tenant,
                        {
                            "command": "uv",
                            "args": OLD,
                            "_plugin_name": "other_capa",
                            "_connection_key": "primary",
                        },
                    ),
                    # A connection an operator made by hand: no markers.
                    _row(tenant, {"command": "uv", "args": OLD, "marker": "by hand"}),
                ]
            )

        _write(capas_root, version="1.1.0", args=NEW)
        await _install(c, admin)

    rows = await _rows(app_session, tenant)
    assert len(rows) == 4
    own = [r for r in rows if r.config.get("_plugin_name") == NAME]
    launches = sorted((r.config["command"], r.config["args"]) for r in own)
    assert launches == [("/opt/own/demo-mcp", ["--fast"]), ("uv", NEW)]
    (other,) = [r for r in rows if r.config.get("_plugin_name") == "other_capa"]
    assert other.config == {
        "command": "uv",
        "args": OLD,
        "_plugin_name": "other_capa",
        "_connection_key": "primary",
    }
    (by_hand,) = [r for r in rows if r.config.get("marker") == "by hand"]
    assert by_hand.config == {"command": "uv", "args": OLD, "marker": "by hand"}


def test_a_shipped_launch_on_a_row_of_another_capa_is_never_rewritten() -> None:
    declared = ToolPackConnection(
        name="demo",
        key="primary",
        server_url="",
        config={"command": "uv", "args": NEW, "tool_notes": {"t": "note"}},
    )
    foreign = _row(
        uuid.uuid4(),
        {"command": "uv", "args": OLD, "_plugin_name": "other_capa", "_connection_key": "primary"},
    )
    _refresh_declared_seams(foreign, declared, {("uv", tuple(OLD))}, plugin=NAME)
    assert foreign.config["args"] == OLD
    wrong_key = _row(
        uuid.uuid4(),
        {"command": "uv", "args": OLD, "_plugin_name": NAME, "_connection_key": "secondary"},
    )
    _refresh_declared_seams(wrong_key, declared, {("uv", tuple(OLD))}, plugin=NAME)
    assert wrong_key.config["args"] == OLD
    own = _row(
        uuid.uuid4(),
        {"command": "uv", "args": OLD, "_plugin_name": NAME, "_connection_key": "primary"},
    )
    _refresh_declared_seams(own, declared, {("uv", tuple(OLD))}, plugin=NAME)
    assert own.config["args"] == NEW


def test_odoo_launches_the_pinned_bridge_alike_in_its_tool_pack_and_setup() -> None:
    pack = tomllib.loads((CAPAS / "odoo_mcp" / "tool_pack.toml").read_text())
    setup = tomllib.loads((CAPAS / "odoo_mcp" / "setup" / "mcp.toml").read_text())
    (conn,) = pack["connections"]
    launch = (conn["config"]["command"], conn["config"]["args"])
    assert launch == ("uv", ["tool", "run", "mcp-server-odoo==0.9.0"])
    assert (setup["command"], setup["args"]) == launch
