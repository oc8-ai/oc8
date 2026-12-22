"""An update of a tool pack that changes how its bridge is launched reaches
the connections already installed -- but only those still launched the way
an earlier version of the same capa shipped. A launch an operator set by
hand is theirs, and an update never touches it; nor a connection of another
capa, or one an operator made, that merely shares the name.

Odoo is the case that needed it: 1.12.0 launched the unpinned
`uv tool run mcp-server-odoo`, which resolved the package on every spawn.
Without this, every tenant that installed Odoo before the pin would keep
the unpinned launch however often the capa was updated.

1.13.0 launches the capa's own bridge, `python -m mcp_bridge`, which is found
only through the PYTHONPATH the tool pack declares. The two move together.
"""

from __future__ import annotations

import os
import sys
import tomllib
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.mcp_client import McpSession
from oc8.capas.discovery import find_plugin, invalidate_discovery_cache
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.capas.materialise import _refresh_declared_seams
from tests.capas.deferred_capa import reset, use_capas_path
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers

NAME = "launch_demo"
OLD = ["tool", "run", "demo-mcp"]
NEW = ["tool", "run", "demo-mcp==1.0.0"]
OWN_BRIDGE = ["-m", "mcp_bridge"]
OWN_PATH = "/app/capas/launch_demo"
CAPAS = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture
def capas_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    use_capas_path(tmp_path, monkeypatch)
    yield tmp_path
    reset()


def _write(
    root: Path, *, version: str, args: list[str], command: str = "uv", python_path: str = ""
) -> None:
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
                f'command = "{command}"',
                f"args = [{quoted}]",
                "",
                "[connections.config.env]",
                'DEMO_URL = "http://shipped.example"',
                *([f'PYTHONPATH = "{python_path}"'] if python_path else []),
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


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [OLD, NEW], ids=["unpinned", "pinned"])
async def test_an_update_to_an_own_bridge_brings_its_python_path_along(
    app_session: AppSessionFactory, capas_root: Path, before: list[str]
) -> None:
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    own_env = {"DEMO_URL": "https://erp.acme.test", "HTTPS_PROXY": "http://proxy:3128"}
    by_hand = {"command": "/opt/own/demo-mcp", "args": ["--fast"], "env": own_env}
    foreign = {
        "command": "uv",
        "args": before,
        "env": own_env,
        "_plugin_name": "other_capa",
        "_connection_key": "primary",
    }
    unmarked = {"command": "uv", "args": before, "env": own_env}
    async with api() as c:
        _write(capas_root, version="1.0.0", args=OLD)
        await _install(c, admin)
        _write(capas_root, version="1.1.0", args=NEW)
        await _install(c, admin)
        async with app_session(tenant) as db:
            (row,) = (await db.execute(select(m.McpConnection))).scalars().all()
            markers = {k: row.config[k] for k in ("_plugin_name", "_connection_key")}
            row.config = {**row.config, "args": before, "env": own_env}
            row.connected = True
            db.add_all([_row(tenant, cfg) for cfg in ({**by_hand, **markers}, foreign, unmarked)])

        _write(capas_root, version="2.0.0", command="python", args=OWN_BRIDGE, python_path=OWN_PATH)
        await _install(c, admin)

    rows = await _rows(app_session, tenant)
    (moved,) = [r for r in rows if r.config["command"] == "python"]
    assert moved.config["args"] == OWN_BRIDGE
    assert moved.config["env"] == {**own_env, "PYTHONPATH": OWN_PATH}
    assert moved.connected, "an update must not take a working connection offline"
    kept = [r.config for r in rows if r.id != moved.id]
    assert len(kept) == 3
    for config in ({**by_hand, **markers}, foreign, unmarked):
        assert config in kept


def _odoo() -> ToolPackConnection:
    found = find_plugin("odoo_mcp", [str(CAPAS)])
    assert found is not None and found.manifest is not None, found and found.error
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    return pack.connections[0]


#: What 1.12.0 and 1.12.2 shipped.
ODOO_LAUNCHES = {
    ("uv", ("tool", "run", "mcp-server-odoo")),
    ("uv", ("tool", "run", "mcp-server-odoo==0.9.0")),
}
ODOO_PATH = "/app/capas/odoo_mcp"


def _odoo_row(command: str, args: list[str], env: dict[str, str]) -> m.McpConnection:
    return _row(
        uuid.uuid4(),
        {
            "command": command,
            "args": args,
            "env": env,
            "_plugin_name": "odoo_mcp",
            "_connection_key": "primary",
        },
    )


@pytest.mark.parametrize("launch", sorted(ODOO_LAUNCHES))
def test_an_odoo_connection_on_a_shipped_launch_gets_the_own_bridge(
    launch: tuple[str, tuple[str, ...]],
) -> None:
    row = _odoo_row(launch[0], list(launch[1]), {"ODOO_URL": "https://erp.acme.test"})
    _refresh_declared_seams(row, _odoo(), ODOO_LAUNCHES, plugin="odoo_mcp")
    assert (row.config["command"], row.config["args"]) == ("python", ["-m", "mcp_bridge"])
    assert row.config["env"] == {"ODOO_URL": "https://erp.acme.test", "PYTHONPATH": ODOO_PATH}


@pytest.mark.parametrize(
    ("own", "after"),
    [
        ("/srv/patches", f"{ODOO_PATH}:/srv/patches"),
        (ODOO_PATH, ODOO_PATH),
        (f"/srv/patches:{ODOO_PATH}", f"{ODOO_PATH}:/srv/patches"),
        ("", ODOO_PATH),
    ],
)
def test_an_own_python_path_stays_behind_the_declared_one(own: str, after: str) -> None:
    """Kept, because it is the operator's; second, because `mcp_bridge` has to
    be the capa's or the connection does not start."""
    row = _odoo_row("uv", ["tool", "run", "mcp-server-odoo"], {"PYTHONPATH": own})
    _refresh_declared_seams(row, _odoo(), ODOO_LAUNCHES, plugin="odoo_mcp")
    assert row.config["env"]["PYTHONPATH"] == after


def test_the_new_launch_without_its_python_path_is_completed() -> None:
    """A capas tree refreshed and updated before the app: the older app moved
    the command alone, and no later update would see an old launch again."""
    row = _odoo_row("python", ["-m", "mcp_bridge"], {"ODOO_DB": "acme"})
    _refresh_declared_seams(row, _odoo(), ODOO_LAUNCHES, plugin="odoo_mcp")
    assert row.config["env"] == {"ODOO_DB": "acme", "PYTHONPATH": ODOO_PATH}
    # Somebody's own copy of the bridge is not ours to redirect.
    copy = _odoo_row("python", ["-m", "mcp_bridge"], {"PYTHONPATH": "/srv/my-bridge"})
    _refresh_declared_seams(copy, _odoo(), ODOO_LAUNCHES, plugin="odoo_mcp")
    assert copy.config["env"] == {"PYTHONPATH": "/srv/my-bridge"}


def test_odoo_launches_its_own_bridge_alike_in_its_tool_pack_and_setup() -> None:
    pack = tomllib.loads((CAPAS / "odoo_mcp" / "tool_pack.toml").read_text())
    setup = tomllib.loads((CAPAS / "odoo_mcp" / "setup" / "mcp.toml").read_text())
    (conn,) = pack["connections"]
    launch = (conn["config"]["command"], conn["config"]["args"])
    assert launch == ("python", ["-m", "mcp_bridge"])
    assert (setup["command"], setup["args"]) == launch
    assert conn["config"]["env"]["PYTHONPATH"] == ODOO_PATH
    assert setup["env"] == {"PYTHONPATH": ODOO_PATH}


@pytest.mark.asyncio
async def test_an_updated_odoo_connection_starts_the_own_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """From the refreshed row to a running server, as a run launches it: only
    the capas folder differs from the image, and the current one is not it."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
    )
    row = _odoo_row(
        "uv",
        ["tool", "run", "mcp-server-odoo==0.9.0"],
        {
            "ODOO_URL": "http://127.0.0.1:9",
            "ODOO_DB": "none",
            "ODOO_USER": "nobody",
            "ODOO_PASSWORD": "not-a-secret",
            "ODOO_API_KEY": "not-a-secret",
        },
    )
    _refresh_declared_seams(row, _odoo(), ODOO_LAUNCHES, plugin="odoo_mcp")
    assert row.config["command"] == "python"
    env = {k: v.replace("/app/capas", str(CAPAS)) for k, v in row.config["env"].items()}
    async with McpSession(row.config["command"], row.config["args"], env) as session:
        served = {tool.name for tool in session.tools}
    scopes = _odoo().scopes
    assert isinstance(scopes, dict)
    declared = [*scopes["read"], *scopes["modify"]]
    assert len(declared) == len(set(declared))
    assert set(declared) == served
