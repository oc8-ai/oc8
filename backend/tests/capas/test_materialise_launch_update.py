"""An update of a tool pack that changes how its bridge is launched reaches
the connections already installed -- but only those still launched the way
an earlier version of the same capa shipped. A launch an operator set by
hand is theirs, and an update never touches it.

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


@pytest.mark.asyncio
async def test_an_update_moves_a_shipped_launch_and_keeps_an_operators(
    app_session: AppSessionFactory, capas_root: Path
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    _write(capas_root, version="1.0.0", args=OLD)
    async with api() as c:
        await _install(c, admin)
        (shipped,) = await _rows(app_session, tenant)
        assert shipped.config["args"] == OLD
        # A second row whose launch an operator chose by hand.
        async with app_session(tenant) as db:
            config = {**shipped.config, "command": "/opt/own/demo-mcp", "args": ["--fast"]}
            db.add(
                m.McpConnection(
                    tenant_id=tenant,
                    name="demo",
                    server_url="",
                    transport="stdio",
                    scopes=[],
                    config=config,
                    connected=False,
                    health={},
                )
            )

        _write(capas_root, version="1.1.0", args=NEW)
        await _install(c, admin)

    shipped_after, own_after = await _rows(app_session, tenant)
    assert (shipped_after.config["command"], shipped_after.config["args"]) == ("uv", NEW)
    assert (own_after.config["command"], own_after.config["args"]) == (
        "/opt/own/demo-mcp",
        ["--fast"],
    )


def test_odoo_launches_the_pinned_bridge_alike_in_its_tool_pack_and_setup() -> None:
    pack = tomllib.loads((CAPAS / "odoo_mcp" / "tool_pack.toml").read_text())
    setup = tomllib.loads((CAPAS / "odoo_mcp" / "setup" / "mcp.toml").read_text())
    (conn,) = pack["connections"]
    launch = (conn["config"]["command"], conn["config"]["args"])
    assert launch == ("uv", ["tool", "run", "mcp-server-odoo==0.9.0"])
    assert (setup["command"], setup["args"]) == launch
