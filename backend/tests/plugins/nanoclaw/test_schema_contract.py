"""The fixture schema in test_session_db.py is a copy. This is the original.

If a nanoclaw pin bump renames a column oc8 writes or reads, this test goes red
and test_session_db.py stays green -- which is exactly why it exists.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

# tests/plugins/nanoclaw/test_schema_contract.py -> repo root -> plugins/nanoclaw_runtime.
# See test_messages.py for why this is per-file rather than pytest's `pythonpath`.
# Module-top form, because this file's plugin import is module-level (collection time).
PLUGIN_ROOT = Path(__file__).resolve().parents[4] / "capas" / "nanoclaw_runtime"


def _evict() -> None:
    """Drop every cached `runtime`/`runtime.*` module from sys.modules.

    `runtime` is the package name EVERY `runtime_adapter` plugin now ships --
    nanoclaw_runtime, claude_code_runtime, codex_runtime and opencode_runtime,
    four plugins behind one top-level module name (design §2) -- and
    sys.modules is keyed by NAME, not by path. Called SYMMETRICALLY, before
    the import AND after it: before, so a sibling runtime's cached copy cannot
    answer ours; after, so nothing generic is left cached for anyone else.
    The trailing half is the load-bearing one -- `loader.import_entry_point`
    (Task 6's collision fix) only evicts modules IT ITSELF introduced, so a
    `runtime` left cached here makes a later `find_plugin`/`load_plugin` for
    one of the other three silently hand back THIS plugin's `register`.
    """
    for _stale in [n for n in sys.modules if n == "runtime" or n.startswith("runtime.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from runtime.session import (  # noqa: E402
    agent_image,
    provision_session,
    provisioner_image,
    runner_src,
    write_routing,
)
from runtime.session_db import ack_status, read_messages_out, write_message_in  # noqa: E402

from oc8.sandbox import get_sandbox_driver  # noqa: E402
from oc8.sandbox.types import BindMount, SandboxSpec  # noqa: E402

# Symmetric with the insert above -- see `_evict`'s docstring for why the
# trailing half is the load-bearing one.
_evict()
sys.path.remove(str(PLUGIN_ROOT))

pytestmark = pytest.mark.skipif(shutil.which("docker") is None, reason="needs docker")

_WRITTEN = {"id", "seq", "kind", "timestamp", "status", "trigger", "content"}
_READ_OUT = {"seq", "kind", "content", "timestamp"}
_READ_ACK = {"message_id", "status"}


def _columns(db: str, table: str) -> set[str]:
    with sqlite3.connect(db) as conn:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


async def test_the_pinned_image_creates_the_columns_oc8_uses(tmp_path: Path) -> None:
    """Provision through the plugin's OWN function, not a hand-written docker
    command: a test that invokes the image differently would keep passing while
    the real call site is broken."""
    agent, run = uuid.uuid4(), uuid.uuid4()
    session = await provision_session(
        str(tmp_path),
        tenant_id=uuid.uuid4(),
        agent_id=agent,
        run_id=run,
        image=provisioner_image(),
        driver=get_sandbox_driver(),
    )
    tmp_path = type(tmp_path)(session)  # assertions below read the session dir

    assert _WRITTEN <= _columns(f"{tmp_path}/inbound.db", "messages_in")
    assert _READ_OUT <= _columns(f"{tmp_path}/outbound.db", "messages_out")
    assert _READ_ACK <= _columns(f"{tmp_path}/outbound.db", "processing_ack")


async def test_the_session_dbs_use_the_journal_mode_the_harness_requires(tmp_path: Path) -> None:
    """Upstream's connection.ts states inbound.db MUST be journal_mode=DELETE:
    the container's reader can otherwise sit on a stale snapshot and never see
    the host's writes. Today SQLite's default happens to match, which is luck,
    not a contract -- so assert the contract."""
    agent, run = uuid.uuid4(), uuid.uuid4()
    session = await provision_session(
        str(tmp_path),
        tenant_id=uuid.uuid4(),
        agent_id=agent,
        run_id=run,
        image=provisioner_image(),
        driver=get_sandbox_driver(),
    )

    for name in ("inbound.db", "outbound.db"):
        with sqlite3.connect(f"{session}/{name}") as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode.lower() == "delete", f"{name} is in {mode}"


async def test_the_pinned_schema_is_one_oc8_works_with(tmp_path: Path) -> None:
    """session_db refuses a schema that calculates anything. If a pin bump brings such a
    column, default or trigger, every run would fail: here first."""
    run = uuid.uuid4()
    session = await provision_session(
        str(tmp_path),
        tenant_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        run_id=run,
        image=provisioner_image(),
        driver=get_sandbox_driver(),
    )
    write_routing(session, run_id=run)
    message = write_message_in(session, text="Hallo", platform_id=str(run))
    assert read_messages_out(session, after_seq=0) == []
    assert ack_status(session, message) is None
    with sqlite3.connect(f"{session}/inbound.db") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT seq, status FROM messages_in").fetchall() == [(2, "pending")]


def _is_here(image: str, source: str) -> bool:
    known = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    return known.returncode == 0 and os.path.isdir(source)


async def test_a_session_the_agent_has_opened_is_one_oc8_works_with(tmp_path: Path) -> None:
    """The agent-runner brings the schema up to date by itself when it opens the session, and
    from then on oc8 reads what it made."""
    image, source = agent_image(), runner_src()
    if not _is_here(image, source):
        pytest.skip("needs the agent image and the agent-runner's source")
    driver, run, tenant = get_sandbox_driver(), uuid.uuid4(), uuid.uuid4()
    session = await provision_session(
        str(tmp_path),
        tenant_id=tenant,
        agent_id=uuid.uuid4(),
        run_id=run,
        image=provisioner_image(),
        driver=driver,
    )
    # As if made by an earlier pin, so that the agent-runner has something to add.
    with sqlite3.connect(f"{session}/outbound.db") as conn:
        conn.executescript("DROP TABLE container_state; DROP TABLE session_state;")
    handle = await driver.provision(
        SandboxSpec(
            image=image,
            command=["bash", "-c", "exec bun run /app/src/index.ts"],
            mounts=[
                BindMount(session, "/workspace", readonly=False),
                BindMount(source, "/app/src", readonly=True),
            ],
            network_disabled=True,
        )
    )
    try:
        for _ in range(120):
            if _columns(f"{session}/outbound.db", "container_state"):
                break
            await asyncio.sleep(0.5)
        else:
            pytest.fail(f"the agent-runner did not open the session: {await driver.logs(handle)}")
    finally:
        await driver.teardown(handle)
    assert _columns(f"{session}/outbound.db", "session_state")

    write_routing(session, run_id=run)
    message = write_message_in(session, text="Hallo", platform_id=str(run))
    assert read_messages_out(session, after_seq=0) == []
    assert ack_status(session, message) is None
