"""A file a tool fetched lands in the isolated run's /workspace/input.

The bridge returns the file as binary MCP content; core keeps it as a file of
the run (`RunFiles.keep`) and, for a call the container shell made, hands the
bytes back beside the result (`ToolResult.files`) so the shell can write them
under /workspace/input. The model reads the path, the file id, the size and
the type -- never the bytes. A run without a container keeps the file the same
way and is told the file id only.
"""

from __future__ import annotations

import base64
import uuid
from typing import Any

import mcp.types as types
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.run_files import RunFiles, bind_run_files, collect_kept_files, render_content
from tests.api.test_internal_agent import _agent_token, _mcp_backed_run

pytestmark = pytest.mark.asyncio

PDF = b"%PDF-1.4 binary \x00\x01\x02 body" * 40
B64 = base64.b64encode(PDF).decode()


def _blocks(name: str = "report.pdf") -> list[Any]:
    return [
        types.TextContent(type="text", text='{"id": "f1", "name": "report.pdf"}'),
        types.EmbeddedResource(
            type="resource",
            resource=types.BlobResourceContents(
                uri=f"attachment:///{name}", mime_type="application/pdf", blob=B64
            ),
        ),
    ]


class _Bridge:
    """A tool server whose every call returns one PDF, through core's own
    rendering -- so `RunFiles.keep` really stores it."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _Bridge:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        return await render_content(_blocks())


async def _post_tools(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    calls: list[dict[str, Any]],
    **extra: Any,
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/tools",
                json={"calls": calls, **extra},
                headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
            )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


async def _kept_rows(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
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


async def test_a_fetched_file_comes_back_for_the_workspace_and_never_to_the_model(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [{"id": "c1", "name": "search_records", "arguments": {}}],
        # What /workspace/input already holds: the fetched file must not
        # take the name of one of them.
        workspace_input=["report.pdf", "notes.txt"],
    )

    (result,) = body["results"]
    assert result["status"] == "ok", result
    (row,) = await _kept_rows(app_session, tenant, run_id)
    (placed,) = result["files"]
    assert placed["path"] == "/workspace/input/report (2).pdf"
    assert placed["file_id"] == str(row.id)
    assert placed["size"] == len(PDF)
    assert placed["mime_type"] == "application/pdf"
    assert base64.b64decode(placed["content_b64"]) == PDF

    output = result["output"]
    assert "/workspace/input/report (2).pdf" in output
    assert str(row.id) in output
    assert "application/pdf" in output
    assert B64[:40] not in output

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        transcript = str(run.context.get("transcript"))
    assert "/workspace/input/report (2).pdf" in transcript
    assert B64[:40] not in transcript
    assert B64[:40] not in str(run.context)


async def test_two_fetches_in_one_batch_get_two_names(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefetched reads (a leading run of reads with parallel tool calls)
    carry their files the same way, and the second never shadows the first."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant, parallel_tool_calls=True)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"n": 1}},
            {"id": "c2", "name": "search_records", "arguments": {"n": 2}},
        ],
        workspace_input=[],
    )

    paths = [f["path"] for r in body["results"] for f in r["files"]]
    assert paths == ["/workspace/input/report.pdf", "/workspace/input/report (2).pdf"]
    assert len(await _kept_rows(app_session, tenant, run_id)) == 2


async def test_a_caller_that_cannot_write_files_is_told_the_file_id_only(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A /tools call without `workspace_input` (an older shell, or a program
    calling a tool) gets no bytes and is told no path it would not find."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    body = await _post_tools(
        tenant, agent_id, run_id, [{"id": "c1", "name": "search_records", "arguments": {}}]
    )

    (result,) = body["results"]
    assert result["files"] == []
    (row,) = await _kept_rows(app_session, tenant, run_id)
    assert str(row.id) in result["output"]
    assert "/workspace" not in result["output"]


async def test_in_process_a_fetched_file_is_kept_as_a_run_file_without_a_path(
    app_session: Any, minio_url: str
) -> None:
    """No container, no /workspace: the file is still kept, and the model is
    told its file id -- never a path that does not exist."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
    files = RunFiles(tenant_id=tenant, run_id=run_id, agent_id=agent_id, open_session=app_session)
    with bind_run_files(files):
        output = await render_content(_blocks())

    (row,) = await _kept_rows(app_session, tenant, run_id)
    assert "File kept for this run" in output
    assert f"file id {row.id}" in output
    assert "/workspace" not in output
    assert B64[:40] not in output


async def test_render_content_reports_what_it_kept_to_a_collector(
    app_session: Any, minio_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
    files = RunFiles(tenant_id=tenant, run_id=run_id, agent_id=agent_id, open_session=app_session)
    with bind_run_files(files), collect_kept_files() as kept:
        await render_content(_blocks())
    (row,) = await _kept_rows(app_session, tenant, run_id)
    (file,) = kept
    assert file.file_id == row.id
    assert file.name == "report.pdf"
    assert file.mime_type == "application/pdf"
    assert file.raw == PDF


# --- a held call finished by /step ---------------------------------------------


async def _post_step(
    tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID, body: dict[str, Any] | None
) -> dict[str, Any]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/step",
                headers={"Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}"},
                **({"json": body} if body is not None else {}),
            )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def _held_download_run(app_session: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A run whose download asked a question that is answered now: the next
    /step finishes the call (`_finish_elicitation`) before the model's turn."""
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.api.test_internal_agent import _as_stream

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="done",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "tool_file_arguments": {},
            "tool_file_connections": ["odoo"],
            "pending_elicitation": {
                "connection": "odoo",
                "tool": "search_records",
                "arguments": {"model": "report"},
                "question": "Which version?",
            },
            "clarifications": [{"question": "Which version?", "answer": "latest"}],
        }
        await db.flush()
    return tenant, agent_id, run_id


async def test_a_held_download_reaches_the_workspace_with_the_step_that_finishes_it(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id, run_id = await _held_download_run(app_session, monkeypatch)

    result = await _post_step(tenant, agent_id, run_id, {"workspace_input": ["report.pdf"]})

    (row,) = await _kept_rows(app_session, tenant, run_id)
    (placed,) = result["files"]
    assert placed["path"] == "/workspace/input/report (2).pdf"
    assert placed["file_id"] == str(row.id)
    assert base64.b64decode(placed["content_b64"]) == PDF
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        context = str(run.context)
    assert "placed at /workspace/input/report (2).pdf" in context
    assert B64[:40] not in context


async def test_a_held_download_without_a_listing_is_kept_and_placed_nowhere(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that cannot write files (no listing sent) gets no bytes, and
    the model is told the file id, never a path."""
    tenant, agent_id, run_id = await _held_download_run(app_session, monkeypatch)

    result = await _post_step(tenant, agent_id, run_id, None)

    assert result["files"] == []
    (row,) = await _kept_rows(app_session, tenant, run_id)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        transcript = str(run.context.get("transcript"))
    assert str(row.id) in transcript
    assert "/workspace" not in transcript


# --- one response's byte budget ---------------------------------------------------


async def test_files_past_a_responses_byte_budget_stay_run_files_only(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "run_tool_files_max_bytes", len(PDF) + len(PDF) // 2)
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {"id": "c1", "name": "search_records", "arguments": {"n": 1}},
            {"id": "c2", "name": "search_records", "arguments": {"n": 2}},
        ],
        workspace_input=[],
    )

    first, second = body["results"]
    assert [f["path"] for f in first["files"]] == ["/workspace/input/report.pdf"]
    assert second["files"] == []
    rows = await _kept_rows(app_session, tenant, run_id)
    assert len(rows) == 2
    second_id = next(str(r.id) for r in rows if str(r.id) not in first["output"])
    assert f"kept as run file {second_id}" in second["output"]
    assert "not placed in /workspace/input/" in second["output"]
    assert "again in a call of its own" in second["output"]
