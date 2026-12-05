"""A file a CLI agent's tool call fetched through the tool gateway reaches its
workspace.

The CLI runs in its own sandbox; the gateway cannot write into it (a write
after the sandbox's command started is never allowed, see
`SandboxDriver.put_archive`). So the gateway keeps the file as a run file,
as every runtime does, and tells the agent one command that pulls it into
/workspace/input with the run's own token (`OC8_TOKEN` in its env) from a
run-scoped endpoint. The model reads the path, the id, the type, the size
and the command -- never the bytes."""

from __future__ import annotations

import base64
import os
import re
import shlex
import subprocess
import uuid
from pathlib import Path
from typing import Any

import mcp.types as types
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.agent.run_files import render_content
from oc8.config import get_settings
from oc8.main import create_app
from oc8.runtime.input_files import fetch_command
from oc8.storage.attachments import store_attachment_bytes
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

PDF = b"%PDF-1.4 binary \x00\x01\x02 body" * 40
B64 = base64.b64encode(PDF).decode()


class _Fetching(_FakeMcp):
    """A server whose every call answers with one PDF, rendered by core so
    `RunFiles.keep` really keeps it."""

    name = "report.pdf"

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        return await render_content(
            [
                types.TextContent(type="text", text='{"id": "f1"}'),
                types.EmbeddedResource(
                    type="resource",
                    resource=types.BlobResourceContents(
                        uri=f"attachment:///{type(self).name}",
                        mime_type="application/pdf",
                        blob=B64,
                    ),
                ),
            ]
        )


async def _fetch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, name: str = "report.pdf"
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    _Fetching.name = name
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Fetching)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _task = await _seed(db, tenant)
    token = _token(tenant, agent_id, run_id)
    code, body = await _rpc(token, "tools/list")
    assert code == 200, body
    code, body = await _rpc(token, "tools/call", {"name": "search_records", "arguments": {}})
    assert code == 200, body
    result = body["result"]
    assert result["isError"] is False, result
    return tenant, agent_id, run_id, str(result["content"][0]["text"])


async def _get(token: str, run_id: uuid.UUID, file_id: str) -> tuple[int, bytes]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get(
                f"/api/v1/internal/agent/{run_id}/files/{file_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
            return r.status_code, r.content


def _command(text: str) -> str:
    match = re.search(r"run: (python3 -c .+?)\]$", text, re.MULTILINE)
    assert match, text
    return match.group(1)


async def test_a_fetched_file_comes_with_a_command_that_places_it(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tenant, _agent_id, run_id, text = await _fetch(app_session, monkeypatch)

    assert B64[:40] not in text and "%PDF" not in text
    file_id = re.search(r"run file ([0-9a-f-]{36})", text)
    assert file_id, text
    fid = file_id.group(1)
    path = f"/workspace/input/report-{fid[:8]}.pdf"
    assert f"place it at {path}" in text
    # oc8's own line, after the fenced tool answer -- not inside it.
    assert text.rindex(path) > text.rindex('{"id": "f1"}')
    argv = shlex.split(_command(text))
    assert argv[:2] == ["python3", "-c"]
    program = argv[2]
    compile(program, "<fetch>", "exec")
    url = f"{get_settings().internal_base_url}/api/v1/internal/agent/{run_id}/files/{fid}"
    assert repr(url) in program
    assert repr(path) in program
    assert "os.environ['OC8_TOKEN']" in program


async def test_a_hostile_file_name_cannot_reach_the_command(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tenant, _agent_id, _run_id, text = await _fetch(
        app_session, monkeypatch, name="x'; rm -rf ~ #$(id).pdf"
    )

    program = shlex.split(_command(text))[2]
    placed = re.search(r"open\('(/workspace/input/[^']*)'", program)
    assert placed, program
    assert re.fullmatch(r"/workspace/input/[A-Za-z0-9._-]+", placed.group(1))
    assert "rm -rf" not in program and "$(" not in program


async def test_the_run_token_pulls_its_own_run_file(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id, text = await _fetch(app_session, monkeypatch)
    file_id = re.search(r"run file ([0-9a-f-]{36})", text)
    assert file_id

    code, raw = await _get(_token(tenant, agent_id, run_id), run_id, file_id.group(1))

    assert code == 200
    assert raw == PDF


async def test_a_run_file_is_served_to_its_own_run_only(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id, _task = await _seed(db, tenant)
        other_agent, other_run, _ = await _seed(db, tenant)
        theirs = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=other_run,
            filename="theirs.pdf",
            raw=PDF,
            content_type="application/pdf",
        )
    token = _token(tenant, agent_id, run_id)

    # Another run's file, through this run: not found.
    code, _ = await _get(token, run_id, str(theirs.id))
    assert code == 404
    # This run's token on the other run: refused.
    code, _ = await _get(token, other_run, str(theirs.id))
    assert code == 403
    # Another tenant's agent: refused.
    code, _ = await _get(_token(uuid.uuid4(), other_agent, other_run), other_run, str(theirs.id))
    assert code in (403, 404)


async def test_a_file_over_the_cap_is_not_placed_or_served(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "run_tool_files_max_bytes", 100)
    tenant, agent_id, run_id, text = await _fetch(app_session, monkeypatch)

    assert "python3" not in text
    assert "too large to place" in text
    file_id = re.search(r"run file ([0-9a-f-]{36})", text)
    assert file_id
    code, _ = await _get(_token(tenant, agent_id, run_id), run_id, file_id.group(1))
    assert code == 413


def _run_fetch(url: str, path: str) -> subprocess.CompletedProcess[str]:
    """The command as the agent runs it: through a shell, with the token in
    its env."""
    return subprocess.run(
        fetch_command(url=url, path=path),
        shell=True,
        env={**os.environ, "OC8_TOKEN": "t"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_command_places_what_it_fetched(tmp_path: Path) -> None:
    source = tmp_path / "source.pdf"
    source.write_bytes(PDF)
    target = tmp_path / "input" / "report-01a24543.pdf"

    done = _run_fetch(source.as_uri(), str(target))

    assert done.returncode == 0, done.stderr
    assert target.read_bytes() == PDF
    assert "timeout=120" in fetch_command(url=source.as_uri(), path=str(target))


def test_a_failed_fetch_leaves_no_file(tmp_path: Path) -> None:
    target = tmp_path / "input" / "report-01a24543.pdf"

    done = _run_fetch((tmp_path / "missing.pdf").as_uri(), str(target))

    assert done.returncode != 0
    assert not target.exists()


async def test_a_finished_run_serves_no_file(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8 import models as m

    tenant, agent_id, run_id, text = await _fetch(app_session, monkeypatch)
    file_id = re.search(r"run file ([0-9a-f-]{36})", text)
    assert file_id
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "done"

    code, _ = await _get(_token(tenant, agent_id, run_id), run_id, file_id.group(1))

    assert code == 409
