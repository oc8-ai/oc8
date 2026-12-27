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
    form_extra: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    token = _agent_token(tenant, agent_id, token_run or run_id)
    form = {"path": path, **(form_extra or {})}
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
    # A declared type is no way around it: the name decides the type.
    code, _ = await _post_file(
        tenant,
        agent_id,
        run_id,
        "/workspace/output/tool.exe",
        b"MZ",
        form_extra={"mime_type": "text/plain"},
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


async def test_a_name_loses_what_could_mislead_the_reader(app_session: Any, minio_url: str) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    code, body = await _post_file(
        tenant, agent_id, run_id, '/workspace/output/in"voice\u202efdp.txt', b"text"
    )
    assert code == 200, body
    assert body["name"] == "in_voice_fdp.txt"


async def test_a_long_name_keeps_its_extension(app_session: Any, minio_url: str) -> None:
    """The type a file is kept as is read from its extension: a name cut to
    length loses the end of its stem, never the `.pptx`."""
    tenant, agent_id, run_id = await _run(app_session)
    stem = "Quartalsbericht " * 20

    code, body = await _post_file(tenant, agent_id, run_id, f"/workspace/output/{stem}.pptx", DECK)

    assert code == 200, body
    assert body["name"].endswith(".pptx")
    assert len(body["name"]) == 200
    assert body["name"].startswith("Quartalsbericht Quartalsbericht")
    assert body["mime_type"] == PPTX


async def test_the_same_bytes_under_the_same_name_come_back_as_the_same_file(
    app_session: Any, minio_url: str
) -> None:
    tenant, agent_id, run_id = await _run(app_session)
    _, first = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    _, again = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    _, other = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)

    assert again["file_id"] == first["file_id"]
    assert other["file_id"] != first["file_id"]
    assert len(await _run_files(app_session, tenant, run_id)) == 2


async def test_a_run_hands_back_at_most_so_many_files(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "run_workspace_files_max_count", 2)
    tenant, agent_id, run_id = await _run(app_session)
    for n in range(2):
        code, _ = await _post_file(tenant, agent_id, run_id, f"/workspace/o/{n}.txt", b"%d" % n)
        assert code == 200
    code, body = await _post_file(tenant, agent_id, run_id, "/workspace/o/2.txt", b"2")
    assert code == 413
    assert "most one run may" in body["detail"]
    # A file already handed back still comes back.
    code, _ = await _post_file(tenant, agent_id, run_id, "/workspace/o/0.txt", b"0")
    assert code == 200
    assert len(await _run_files(app_session, tenant, run_id)) == 2


async def test_a_run_hands_back_at_most_so_many_bytes(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "run_workspace_files_max_bytes", len(DECK) + 10)
    tenant, agent_id, run_id = await _run(app_session)
    code, _ = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    assert code == 200
    code, body = await _post_file(tenant, agent_id, run_id, "/workspace/output/b.pptx", NEWER)
    assert code == 413
    assert "MB of files" in body["detail"]


async def test_a_declared_length_over_the_cap_is_refused_unread(
    app_session: Any, minio_url: str
) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    tenant, agent_id, run_id = await _run(app_session)
    read: list[int] = []

    async def body() -> Any:
        for _ in range(4):
            read.append(1)
            yield b"x" * 1024

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/files",
                content=body(),
                headers={
                    "Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}",
                    "Content-Type": "multipart/form-data; boundary=b",
                    "Content-Length": str(MAX_ATTACHMENT_BYTES * 2),
                },
            )
    assert r.status_code == 413, r.text
    assert len(read) < 4


async def test_a_body_streaming_past_the_cap_is_refused_before_it_ends(
    app_session: Any, minio_url: str
) -> None:
    from asgi_lifespan import LifespanManager
    from httpx import ASGITransport, AsyncClient

    from oc8.main import create_app

    tenant, agent_id, run_id = await _run(app_session)
    chunk = b"\0" * (1024 * 1024)
    chunks = MAX_ATTACHMENT_BYTES // len(chunk) + 20
    sent: list[int] = []

    async def body() -> Any:
        yield (
            b'--b\r\nContent-Disposition: form-data; name="path"\r\n\r\n'
            b"/workspace/output/big.pptx\r\n"
            b'--b\r\nContent-Disposition: form-data; name="content"; filename="big.pptx"\r\n'
            b"\r\n"
        )
        for _ in range(chunks):
            sent.append(1)
            yield chunk
        yield b"\r\n--b--\r\n"

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/internal/agent/{run_id}/files",
                content=body(),
                headers={
                    "Authorization": f"Bearer {_agent_token(tenant, agent_id, run_id)}",
                    "Content-Type": "multipart/form-data; boundary=b",
                },
            )
    assert r.status_code == 413, r.text
    assert len(sent) < chunks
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
    # For the shell's log: what was offered, and the arguments it declares.
    assert set(body["declared"]) == {"files_update_content", "search_records"}
    assert "file" in body["declared"]["files_update_content"]
    assert body["declared"]["search_records"] == []
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert run.context["tool_withheld"] == {"odoo": []}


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


# --- a file named by its name is pinned before it is held ------------------------------

_UPDATE_SCHEMA = {
    "name": "files_update_content",
    "description": "Replace a file's content.",
    "parameters": {"type": "object", "properties": {"file": {"type": "string"}}},
    "file_arguments": [["file"]],
}


async def _held_by_name_run(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    from tests.api.test_internal_agent import _EmptySchemaSession

    class _Bridge(_EmptySchemaSession):
        async def call(self, name: str, arguments: dict[str, Any]) -> str:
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
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "tool_schemas": [_UPDATE_SCHEMA],
            "tool_file_arguments": {"files_update_content": [["file"]]},
            "tool_file_connections": ["odoo"],
        }
    return tenant, agent_id, run_id


async def test_a_call_naming_a_file_by_name_is_held_with_its_id(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": "deck.pptx"}
    )

    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    async with app_session(tenant) as db:
        approval = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalar_one()
    pinned_args = {"itemId": "i1", "file": held["file_id"]}
    assert approval.payload["arguments"] == pinned_args

    # A newer file of the same name, then the approval of the call as held.
    await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _sig(pinned_args),
                    "tool": "files_update_content",
                    "arguments": pinned_args,
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }
        run.state = "running"
    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", pinned_args)

    assert (code, body["status"]) == (200, "ok"), body
    (call,) = sent
    assert base64_decode(call["file"]["content_base64"]) == DECK


async def test_a_name_several_files_carry_is_refused_before_it_is_held(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": "deck.pptx"}
    )

    assert code == 200
    assert body["status"] != "waiting_for_approval", body
    assert "Several files are named" in body["output"]
    assert sent == []
    async with app_session(tenant) as db:
        approvals = (
            (
                await db.execute(
                    select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )
    assert approvals == []


async def test_step_pins_a_file_named_by_its_name(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model's call is recorded, and handed to the shell, with the id."""
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.api.test_internal_agent import _as_stream, _post_step

    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    async def fake_complete(*args: object, **kw: object) -> CompletionResult:
        return CompletionResult(
            text="",
            tool_calls=[
                ToolCall(
                    id="c1",
                    name="files_update_content",
                    arguments={"itemId": "i1", "file": "deck.pptx"},
                )
            ],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    body = await _post_step(tenant, agent_id, run_id)

    (call,) = body["tool_calls"]
    assert call["arguments"]["file"] == held["file_id"]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        transcript = str(run.context["transcript"])
    assert held["file_id"] in transcript
    assert "'deck.pptx'" not in transcript


# --- a reference that cannot resolve is refused before it is held ----------------------


async def _approvals(app_session: Any, tenant: uuid.UUID) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (
                await db.execute(
                    select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )


async def _foreign_file(app_session: Any, tenant: uuid.UUID) -> str:
    """A deck of another run (of another agent) of `tenant`."""
    async with app_session(tenant) as db:
        row = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=uuid.uuid4(),
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )
    return str(row.id)


async def _refused_unheld(
    app_session: Any, tenant: uuid.UUID, body: dict[str, Any], sent: list[Any]
) -> None:
    assert body["status"] != "waiting_for_approval", body
    assert "If this file was already approved, pass the file id from the approval." in str(
        body["output"]
    )
    assert sent == []
    assert await _approvals(app_session, tenant) == []


async def test_a_workspace_path_the_shell_did_not_hand_over_is_refused_unheld(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)

    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "files_update_content",
        {"itemId": "i1", "file": "/workspace/output/deck.pptx"},
    )

    assert code == 200
    assert "was not handed over as a file of this run" in body["output"]
    await _refused_unheld(app_session, tenant, body, sent)


async def test_another_runs_file_id_is_refused_unheld(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    other = await _foreign_file(app_session, tenant)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": other}
    )

    assert code == 200
    assert "There is no file" in body["output"]
    await _refused_unheld(app_session, tenant, body, sent)


async def test_another_tenants_file_id_is_refused_unheld(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    # The same run id, even: only the tenant differs.
    stranger = uuid.uuid4()
    async with app_session(stranger) as db:
        row = await store_attachment_bytes(
            db,
            tenant_id=stranger,
            owner_type="agent_run",
            owner_id=run_id,
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": str(row.id)}
    )

    assert code == 200
    await _refused_unheld(app_session, tenant, body, sent)
    assert await _approvals(app_session, stranger) == []


async def test_a_file_id_of_the_run_is_held_as_it_is(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    arguments = {"itemId": "i1", "file": f"file:{held['file_id']}"}

    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", arguments)

    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == arguments
    assert [f["file_id"] for f in approval.payload["files"]] == [held["file_id"]]
    assert all(f["resolved"] for f in approval.payload["files"])
    assert sent == []


async def test_a_resumed_leg_that_sends_the_path_again_is_told_to_pass_the_id(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held leg handed the file over and its call was approved by id. The
    resumed leg starts without that leg's /workspace/output, so the shell
    cannot hand the path over again: the call is refused -- not held a second
    time -- and the model is told to pass the approved file's id."""
    from tests.api.test_internal_agent_files import _post_tools

    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    pinned_args = {"itemId": "i1", "file": held["file_id"]}
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _sig(pinned_args),
                    "tool": "files_update_content",
                    "arguments": pinned_args,
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }

    body = await _post_tools(
        tenant,
        agent_id,
        run_id,
        [
            {
                "id": "c1",
                "name": "files_update_content",
                "arguments": {"itemId": "i1", "file": "/workspace/output/deck.pptx"},
            }
        ],
    )

    (result,) = body["results"]
    await _refused_unheld(app_session, tenant, result, sent)
    assert "/workspace/output/deck.pptx" in result["output"]


# --- a run whose tool list predates file references ------------------------------------

_LEGACY_SCHEMA = {k: v for k, v in _UPDATE_SCHEMA.items() if k != "file_arguments"}


async def _legacy_run(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A run whose tools were listed before file references existed: its
    schemas name no file argument and it keeps no record of them, while its
    server, listed today, takes a file at `file`."""
    from oc8.agent import mcp_client
    from oc8.modelrouter.types import NeutralTool

    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, sent)
    # The session `_held_by_name_run` put in place, listing what the server offers today.
    mcp_client.McpSession.tools = [
        NeutralTool(
            name="files_update_content",
            description="Replace a file's content.",
            parameters={"type": "object", "properties": {"file": {"type": "string"}}},
            file_arguments=(("file",),),
        )
    ]
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **{
                k: v
                for k, v in run.context.items()
                if k not in ("tool_file_arguments", "tool_file_connections")
            },
            "tool_schemas": [_LEGACY_SCHEMA],
        }
    return tenant, agent_id, run_id


async def test_a_run_listed_before_file_references_still_pins_a_name(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": "deck.pptx"}
    )

    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {"itemId": "i1", "file": held["file_id"]}
    assert sent == []
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        assert run.context["tool_file_arguments"] == {"files_update_content": [["file"]]}


async def test_a_run_listed_before_file_references_refuses_a_file_out_of_its_reach(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)
    other = await _foreign_file(app_session, tenant)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": other}
    )

    assert code == 200
    await _refused_unheld(app_session, tenant, body, sent)


async def test_a_call_whose_file_arguments_cannot_be_told_is_refused(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)
    await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    async with app_session(tenant) as db:
        names = (
            (
                await db.execute(
                    select(m.McpConnection.name).where(m.McpConnection.tenant_id == tenant)
                )
            )
            .scalars()
            .all()
        )

    async def _system_down(*_a: Any, **_kw: Any) -> tuple[Any, ...]:
        return [], {}, [{"name": name, "reason": "down"} for name in names], [], []

    monkeypatch.setattr("oc8.api.v1.internal_agent._list_connection_tools", _system_down)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": "deck.pptx"}
    )

    assert code == 200
    assert body["status"] != "waiting_for_approval", body
    assert "which of its arguments take a file" in body["output"]
    assert sent == []
    assert await _approvals(app_session, tenant) == []


async def test_an_approval_of_a_bare_name_does_not_run_whatever_carries_it_now(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call approved while its file was named by its name only is not run
    with the file that carries that name now: it is held again, by id."""
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)
    by_name = {"itemId": "i1", "file": "deck.pptx"}
    _, newer = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "resolved_tool_approvals": [
                {
                    "sig": _sig(by_name),
                    "tool": "files_update_content",
                    "arguments": by_name,
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }

    code, body = await _post_tool(tenant, agent_id, run_id, "files_update_content", by_name)

    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    assert sent == []
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**by_name, "file": newer["file_id"]}


async def test_an_answered_call_approved_by_a_bare_name_is_held_again_by_id(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that asked a question and was approved while it named its file
    by its name only (parked before file references) does not run, once
    answered, with the file that carries that name now: it is held again, by
    id."""
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.api.test_internal_agent import _as_stream, _post_step

    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)

    async def _pool_call(*_a: Any, arguments: dict[str, Any], **_kw: Any) -> str:
        sent.append(arguments)
        return '{"id": "item-1"}'

    async def _no_turn(*_a: object, **_kw: object) -> CompletionResult:
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="fake",
            model="fake",
        )

    monkeypatch.setattr("oc8.agent.mcp_pool.call", _pool_call)
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(_no_turn)
    )
    by_name = {"itemId": "i1", "file": "deck.pptx"}
    _, newer = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", NEWER)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        connection = (
            await db.execute(
                select(m.McpConnection.name).where(m.McpConnection.tenant_id == tenant)
            )
        ).scalar_one()
        run.context = {
            **run.context,
            "transcript": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
            "pending_elicitation": {
                "connection": connection,
                "tool": "files_update_content",
                "advertised": "files_update_content",
                "arguments": by_name,
                "question": "Which drive?",
                "merged": True,
            },
            "clarifications": [{"question": "Which drive?", "answer": "d1"}],
            "resolved_tool_approvals": [
                {
                    "sig": _sig(by_name),
                    "tool": "files_update_content",
                    "arguments": by_name,
                    "decision": "approve",
                    "approval_id": "a1",
                }
            ],
        }

    body = await _post_step(tenant, agent_id, run_id)

    assert body.get("status_override") == "waiting_for_approval", body
    assert sent == []
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {**by_name, "file": newer["file_id"]}


async def _listed_while_down(
    app_session: Any, monkeypatch: pytest.MonkeyPatch, sent: list[dict[str, Any]]
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A run whose listing covered another system only -- its own was down --
    so its record says nothing of `files_update_content`, which takes a file."""
    tenant, agent_id, run_id = await _legacy_run(app_session, monkeypatch, sent)
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        run.context = {
            **run.context,
            "tool_file_arguments": {},
            "tool_file_connections": ["another-system"],
        }
    return tenant, agent_id, run_id


async def test_a_tool_of_a_system_down_while_listing_is_not_taken_to_take_no_file(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _listed_while_down(app_session, monkeypatch, sent)
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": "deck.pptx"}
    )

    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    (approval,) = await _approvals(app_session, tenant)
    assert approval.payload["arguments"] == {"itemId": "i1", "file": held["file_id"]}
    assert sent == []


async def test_a_tool_of_a_system_still_down_is_refused(
    app_session: Any, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, Any]] = []
    tenant, agent_id, run_id = await _listed_while_down(app_session, monkeypatch, sent)
    other = await _foreign_file(app_session, tenant)

    async def _still_down(*_a: Any, **_kw: Any) -> tuple[Any, ...]:
        return [], {}, [], [], []

    monkeypatch.setattr("oc8.api.v1.internal_agent._list_connection_tools", _still_down)

    code, body = await _post_tool(
        tenant, agent_id, run_id, "files_update_content", {"itemId": "i1", "file": other}
    )

    assert code == 200
    assert body["status"] != "waiting_for_approval", body
    assert "which of its arguments take a file" in body["output"]
    assert sent == []
    assert await _approvals(app_session, tenant) == []
