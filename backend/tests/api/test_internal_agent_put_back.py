"""A file of the isolated run's /workspace goes back to a tool by reference.

Before a call leaves the container, its shell hands every workspace path in a
file argument over to `POST /internal/agent/{run_id}/files` and passes the
returned file id instead. The call -- and an approval held on it -- then names
those exact bytes: a newer file written under the same name later is another
file with another id, and `resolve_file_arguments` turns the id into the bytes
inside the bridge call, under the run-file visibility rules as they stand.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.run_files import current_run_files, resolve_file_arguments
from oc8.modelrouter import ToolCall
from oc8.storage import s3
from oc8.storage.attachments import MAX_ATTACHMENT_BYTES, store_attachment_bytes
from tests.api.test_internal_agent import _agent_token, _mcp_backed_run, _post_tool

pytestmark = pytest.mark.asyncio

PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DECK = b"PK\x03\x04 deck the approver saw \x00\x01" * 40
NEWER = b"PK\x03\x04 a newer deck, same name \x00\x02" * 40


async def _post_file(
    tenant: uuid.UUID,
    agent_id: uuid.UUID,
    run_id: uuid.UUID,
    path: str,
    data: bytes,
    *,
    token_run: uuid.UUID | None = None,
    mime_type: str | None = None,
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, token_run or run_id)
    form = {"path": path, **({"mime_type": mime_type} if mime_type else {})}
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/files",
                data=form,
                files={"content": (path.rsplit("/", 1)[-1], data)},
                headers={"Authorization": f"Bearer {token}"},
            )
    return r.status_code, (r.json() if r.content else {})


async def _run_files(app_session: Any, tenant: uuid.UUID, run_id: uuid.UUID) -> list[Any]:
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


async def _run(app_session: Any) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
    return tenant, agent_id, run_id


# --- the endpoint ------------------------------------------------------------------


async def test_a_workspace_file_is_kept_as_a_file_of_the_run(
    app_session: Any, minio_url: str
) -> None:
    tenant, agent_id, run_id = await _run(app_session)

    code, body = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    assert code == 200, body
    (row,) = await _run_files(app_session, tenant, run_id)
    assert body == {
        "file_id": str(row.id),
        "name": "deck.pptx",
        "size": len(DECK),
        "mime_type": PPTX,
    }
    assert await s3.get_object(row.bucket_key) == DECK


async def test_an_empty_workspace_file_is_kept(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    code, body = await _post_file(tenant, agent_id, run_id, "/workspace/output/notes.txt", b"")
    assert code == 200, body
    assert body["size"] == 0


async def test_a_token_of_another_run_is_refused(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    code, _ = await _post_file(
        tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK, token_run=uuid.uuid4()
    )
    assert code in (401, 403)
    assert await _run_files(app_session, tenant, run_id) == []


async def test_a_run_that_has_ended_takes_no_file(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "done"

    code, _ = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    assert code == 409
    assert await _run_files(app_session, tenant, run_id) == []


async def test_a_type_outside_the_allowlist_is_refused(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    code, _ = await _post_file(tenant, agent_id, run_id, "/workspace/output/tool.exe", b"MZ")
    assert code == 415
    code, _ = await _post_file(
        tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK, mime_type="text/x-msdos"
    )
    assert code == 415
    assert await _run_files(app_session, tenant, run_id) == []


async def test_a_file_over_the_cap_is_refused(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    big = b"\x00" * (MAX_ATTACHMENT_BYTES + 1)
    code, _ = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", big)
    assert code == 413
    assert await _run_files(app_session, tenant, run_id) == []


@pytest.mark.parametrize(
    "path", ["/etc/passwd", "/workspace/../etc/passwd.txt", "/workspace/", "deck.pptx"]
)
async def test_a_path_that_names_no_workspace_file_is_refused(
    app_session: Any, minio_url: str, path: str
) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    code, _ = await _post_file(tenant, agent_id, run_id, path, b"text")
    assert code == 422
    assert await _run_files(app_session, tenant, run_id) == []


# --- /step tells the shell which arguments take a file -------------------------------


async def test_step_names_the_file_arguments_of_each_call(
    app_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.modelrouter.types import CompletionResult, NeutralTool, Usage
    from tests.api.test_internal_agent import _as_stream, _EmptySchemaSession, _post_step

    class _Session(_EmptySchemaSession):
        tools = [
            NeutralTool(
                name="files_update_content",
                description="Replace a file's content.",
                parameters={"type": "object", "properties": {"file": {"type": "string"}}},
                file_arguments=(("file",),),
            ),
            NeutralTool(
                name="search_records",
                description="Search.",
                parameters={"type": "object", "properties": {}},
            ),
        ]

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        tools = kw.get("tools") or []
        # The model's copy of the tool carries no file arguments.
        assert all("file_arguments" not in str(t.parameters) for t in tools)  # type: ignore[attr-defined]
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="files_update_content",
                    arguments={"file": "/workspace/output/deck.pptx"},
                ),
                ToolCall(id="c2", name="search_records", arguments={}),
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)

    body = await _post_step(tenant, agent_id, run_id)

    first, second = body["tool_calls"]
    assert first["file_arguments"] == [["file"]]
    assert "file_arguments" not in second


# --- an approval pins the bytes by id --------------------------------------------------


async def test_an_approved_upload_sends_the_bytes_the_approver_saw(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approval held on `files_update_content(file=<id>)`: a later file of
    the run under the same name does not change what the approved call
    uploads; the approved call with the same id runs, another id asks again."""
    from tests.api.test_internal_agent import _EmptySchemaSession

    sent: list[dict[str, Any]] = []

    class _Bridge(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            # What a session does with a marked argument before the call leaves.
            sent.append(await resolve_file_arguments(arguments, [("file",)], current_run_files()))
            return '{"id": "item-1"}'

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(
            db,
            tenant,
            destructive_tools=["files_update_content"],
            approval_templates={"files_update_content": "Replace {itemId}?"},
        )
    code, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    assert code == 200, held
    held_args = {"driveId": "d1", "itemId": "i1", "file": held["file_id"]}

    # Unapproved, the call is held for a person.
    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", held_args)
    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    assert sent == []

    # The agent writes the file again under the same name, then the person
    # approves the call as held.
    code, newer = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)
    assert code == 200, newer
    assert newer["file_id"] != held["file_id"]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _sig(held_args),
                    "tool": "files_update_content",
                    "arguments": held_args,
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }
        run.state = "running"

    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", held_args)
    assert (code, body["status"]) == (200, "ok"), body
    (call,) = sent
    assert call["file"]["file_id"] == held["file_id"]
    assert base64_decode(call["file"]["content_base64"]) == DECK

    # The newer file is another file: its call is asked again.
    newer_args = {**held_args, "file": newer["file_id"]}
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.state = "running"
    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", newer_args)
    assert body["status"] == "waiting_for_approval", body
    assert len(sent) == 1


async def test_a_file_of_another_run_cannot_be_uploaded_by_id(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `file` argument takes the run's visible files only, as
    `RunFiles` decides them: another run's file id is refused."""
    from tests.api.test_internal_agent import _EmptySchemaSession

    sent: list[dict[str, Any]] = []

    class _Bridge(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            sent.append(await resolve_file_arguments(arguments, [("file",)], current_run_files()))
            return "{}"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Bridge)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        other = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=uuid.uuid4(),
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": str(other.id)}
    )

    assert code == 200
    assert "no file" in body["output"]
    assert sent == []


def _sig(arguments: dict[str, Any]) -> str:
    from oc8.agent.harness.calls import call_sig

    return call_sig(ToolCall(id="x", name="files_update_content", arguments=arguments))


def base64_decode(text: str) -> bytes:
    import base64

    return base64.b64decode(text)
