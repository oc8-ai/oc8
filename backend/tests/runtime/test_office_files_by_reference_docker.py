"""An office file fetched, edited and put back by reference, end to end, in
the isolated runtime against a real Docker sandbox running the office image.

The run, leg by leg:

1. The agent calls `files_download(driveId, itemId)`: the microsoft365
   bridge fetches the deck from Graph, core keeps it as a run file and the
   shell writes it to `/workspace/input/deck.pptx`.
2. It runs a shell command in the container: python-pptx changes the
   deck's title into `/workspace/output/deck.pptx`, and the pptx skill's
   `render_check.py` checks the result with LibreOffice.
3. It calls `files_update_content(..., file="/workspace/output/deck.pptx")`:
   the shell hands the file over (`POST /internal/agent/{run}/files`) and
   passes the id it gets back; core pins the call to that id and, since the
   department's frame wants a person for this tool, holds it on a card that
   names the file. oc8 renders the card's previews in the background, in a
   sandbox of the office image.
4. A person approves the card through the API; the run's next leg replays
   the approved call, and Graph receives the bytes of the file on the card.

What is real: the executor, `DockerIsolatedRuntime` and its container (the
office image, `/skills` seeded from the installed capa), the shell
(`oc8.isolated_shell`, this checkout's copy) talking HTTP to the internal API
served by uvicorn on the host, run-file keeping and resolving, the hand-over
endpoint, name pinning, the approval and its card, the preview render in its
own office sandbox, the approval API, the resume, and the microsoft365
bridge's own MCP server and tool handlers.

What is stood in for: the model (a scripted stream that reads the
conversation, so it replays the approved call the way a model follows the
resume instruction), the bridge's stdio subprocess (the same `Server` runs
in process over memory streams -- `McpSession` is otherwise untouched), and
Graph (an `httpx.MockTransport` behind the bridge's own clients, which
records every request).

Skipped when the office image is not built locally
(`docker build -f backend/Dockerfile.isolated-office -t oc8-agent-isolated-office:dev backend`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import io
import json
import re
import socket
import sys
import types
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import docker
import httpx
import pytest
import uvicorn
from mcp.shared.memory import create_client_server_memory_streams
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.capas.discovery import find_plugin
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.config import get_settings
from oc8.main import create_app
from oc8.modelrouter.types import CompletionResult, ToolCall, Usage
from oc8.runtime.executor import execute_run
from oc8.runtime.isolated import DockerIsolatedRuntime
from oc8.runtime.queue import RunMessage
from oc8.runtime.registry import BUILTIN_ISOLATED_RUNTIME_REF
from oc8.runtime.repository import RunRepository
from oc8.runtime.states import RunState
from oc8.runtime.workspace_state import load_workspace
from oc8.sandbox.docker_driver import DockerSandboxDriver
from oc8.sandbox.types import SandboxHandle, SandboxSpec
from oc8.storage import s3
from tests.api.test_internal_agent import _as_stream
from tests.conftest import AppSessionFactory

OFFICE_IMAGE = "oc8-agent-isolated-office:dev"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PNG = b"\x89PNG\r\n\x1a\n"
DRIVE, ITEM = "drive-7", "item-42"
GRAPH = "https://graph.microsoft.com/v1.0"
#: Where Graph's `/content` redirects to: a pre-authenticated download URL.
DOWNLOAD_URL = "https://contoso-my.sharepoint.com/download/deck.pptx?tempauth=x"
_REPO = Path(__file__).resolve().parents[3]
_CAPAS = _REPO / "capas"
_SHELL = _REPO / "backend" / "src" / "oc8" / "isolated_shell.py"


def _no_office_image() -> str | None:
    """Why the test cannot run here, or None. Asked once, at collection, so a
    missing image skips before the database/Redis/MinIO containers start."""
    try:
        docker.from_env().images.get(OFFICE_IMAGE)
    except docker.errors.ImageNotFound:
        return f"{OFFICE_IMAGE} is not built locally"
    except docker.errors.DockerException as exc:
        return f"no Docker: {exc}"
    return None


_SKIP_REASON = _no_office_image()
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or ""),
]

#: The model's run_shell command: record what the fetch placed, edit a copy
#: (never the original in place), then check the copy with the skill.
COMMAND = (
    "set -e; mkdir -p /workspace/output; "
    "ls -l /workspace/input; sha256sum /workspace/input/deck.pptx; "
    'python -c "from pptx import Presentation; '
    "d = Presentation('/workspace/input/deck.pptx'); "
    "d.slides[0].shapes.title.text = 'Quartal geprueft'; "
    "d.save('/workspace/output/deck.pptx')\"; "
    "cd /skills/pptx/scripts; "
    "python render_check.py /workspace/output/deck.pptx; echo render_check=$?"
)
_APPROVED = re.compile(r"APPROVED — carry out exactly this action now: (\S+) with (\{.*\})")


def _deck() -> bytes:
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Quartal"
    slide.placeholders[1].text = "Umsatz, Kosten, Ausblick"
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


# --- the bridge, in process -------------------------------------------------------


def _evict() -> None:
    """Drop every cached `mcp_bridge` module: the name is generic (every capa
    ships one), and sys.modules is keyed by name, not path. Called on both
    sides of the import -- before, so a sibling capa's cached copy cannot
    answer it; after, so nothing generic stays cached for anyone else."""
    for name in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[name]


def _import_bridge() -> tuple[types.ModuleType, types.ModuleType]:
    """The microsoft365 bridge's `__main__` (its MCP server) and `graph`, the
    way the capa's own tests import them: the generic `mcp_bridge` name is
    evicted around the import so no sibling capa answers it."""
    root = str(_CAPAS / "microsoft365")
    _evict()
    sys.path.insert(0, root)
    try:
        from mcp_bridge import __main__ as bridge
        from mcp_bridge import graph
    finally:
        sys.path.remove(root)
        _evict()
    return bridge, graph


@dataclasses.dataclass
class _Graph:
    """Graph as the bridge reaches it: serves the deck, records every request."""

    deck: bytes
    requests: list[httpx.Request] = dataclasses.field(default_factory=list)
    puts: list[bytes] = dataclasses.field(default_factory=list)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        item = f"{GRAPH}/drives/{DRIVE}/items/{ITEM}"
        if request.method == "GET" and url.startswith(f"{item}?"):
            assert request.headers["Authorization"] == "Bearer graph-token"
            return httpx.Response(
                200,
                json={
                    "id": ITEM,
                    "name": "deck.pptx",
                    "size": len(self.deck),
                    "file": {"mimeType": PPTX},
                    "webUrl": "https://contoso-my.sharepoint.com/personal/deck.pptx",
                    "eTag": '"{E1},1"',
                    "lastModifiedDateTime": "2026-12-01T09:00:00Z",
                },
            )
        if request.method == "GET" and url == f"{item}/content":
            return httpx.Response(302, headers={"Location": DOWNLOAD_URL})
        if request.method == "GET" and url == DOWNLOAD_URL:
            # httpx drops the bearer token on a hop to another origin.
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=self.deck)
        if request.method == "PUT" and url == f"{item}/content":
            assert request.headers["Authorization"] == "Bearer graph-token"
            self.puts.append(request.content)
            return httpx.Response(
                200, json={"id": ITEM, "name": "deck.pptx", "size": len(request.content)}
            )
        return httpx.Response(404, json={"error": {"code": "itemNotFound", "message": url}})


def _route_bridge(monkeypatch: pytest.MonkeyPatch, graph_api: _Graph) -> None:
    """`McpSession`'s stdio transport answered by the bridge's own server in
    process, its Graph clients by `graph_api`. Only the bridge module's
    `httpx` is swapped, never the process's."""
    bridge, graph = _import_bridge()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(graph_api.handle)
        return real_client(**kwargs)

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.__dict__.update(httpx.__dict__)
    fake_httpx.AsyncClient = client  # type: ignore[attr-defined]
    monkeypatch.setattr(graph, "httpx", fake_httpx)
    monkeypatch.setenv("GRAPH_ACCESS_TOKEN", "graph-token")

    @contextlib.asynccontextmanager
    async def stdio_client(params: Any, errlog: Any = None) -> AsyncIterator[Any]:
        # The connection's launch, as the pool resolved it.
        assert (params.command, params.args) == ("python", ["-m", "mcp_bridge"]), params
        assert params.env.get("GRAPH_ACCESS_TOKEN") == "graph-token"
        async with create_client_server_memory_streams() as (client_streams, server_streams):
            async with anyio.create_task_group() as tg:

                async def serve() -> None:
                    await bridge.server.run(
                        server_streams[0],
                        server_streams[1],
                        bridge.server.create_initialization_options(),
                    )

                tg.start_soon(serve)
                try:
                    yield client_streams
                finally:
                    tg.cancel_scope.cancel()

    monkeypatch.setattr("oc8.agent.mcp_client.stdio_client", stdio_client)


# --- the model ---------------------------------------------------------------------


class _Model:
    """The model, as a script that reads the conversation: fetch, edit and
    check in the shell, put the file back; on the resumed leg, exactly the
    approved call, then a short answer."""

    def __init__(self) -> None:
        self.turns = 0

    async def complete(self, *args: object, **kw: Any) -> CompletionResult:
        self.turns += 1
        messages = list(kw["messages"])
        done = {msg.name for msg in messages if msg.role == "tool"}
        call: ToolCall | None = None
        approved = next(
            (
                found
                for msg in messages
                if msg.role == "user" and isinstance(msg.content, str)
                for found in [_APPROVED.search(msg.content)]
                if found
            ),
            None,
        )
        if approved is not None:
            if "files_update_content" not in done:
                call = ToolCall(
                    id=f"r{self.turns}",
                    name=approved.group(1),
                    arguments=json.loads(approved.group(2)),
                )
        elif "files_download" not in done:
            call = ToolCall(
                id="c1", name="files_download", arguments={"driveId": DRIVE, "itemId": ITEM}
            )
        elif "run_shell" not in done:
            call = ToolCall(id="c2", name="run_shell", arguments={"command": COMMAND})
        elif "files_update_content" not in done:
            call = ToolCall(
                id="c3",
                name="files_update_content",
                arguments={
                    "driveId": DRIVE,
                    "itemId": ITEM,
                    "file": "/workspace/output/deck.pptx",
                },
            )
        return CompletionResult(
            text="" if call else "Die Präsentation ist aktualisiert.",
            tool_calls=[call] if call else [],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="tool_use" if call else "stop",
            provider="ollama",
            model="m",
        )


# --- the sandbox and the internal API -------------------------------------------------


class _CheckoutShell(DockerSandboxDriver):
    """The real driver. The run's container runs this checkout's shell
    (`python -c <source>`), not the copy baked into the image, which may
    be older; everything else of the spec is the runtime's own."""

    def __init__(self) -> None:
        super().__init__()
        self.specs: list[SandboxSpec] = []

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        self.specs.append(spec)
        return await super().provision(
            dataclasses.replace(
                spec, command=["/opt/venv/bin/python", "-c", _SHELL.read_text(encoding="utf-8")]
            )
        )


def _host_for_containers() -> tuple[str, str]:
    """(address to listen on, host name a container reaches it by)."""
    info = docker.from_env().info()
    if "Docker Desktop" in str(info.get("OperatingSystem", "")):
        return "127.0.0.1", "host.docker.internal"
    bridge = docker.from_env().networks.get("bridge")
    gateway = bridge.attrs["IPAM"]["Config"][0]["Gateway"]
    return gateway, gateway


def _free_port(host: str) -> int:
    with socket.socket() as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


@contextlib.asynccontextmanager
async def _internal_api(listen: str, port: int) -> AsyncIterator[None]:
    """The app, served over HTTP for the container's shell."""
    server = uvicorn.Server(
        uvicorn.Config(create_app(), host=listen, port=port, lifespan="on", log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(60):
            while not server.started:
                if task.done():
                    task.result()
                await asyncio.sleep(0.05)
        yield
    finally:
        server.should_exit = True
        await task


# --- the world ---------------------------------------------------------------------


async def _agent_and_run(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    """The microsoft365 capa installed (its office skills reach `/skills`),
    an isolated agent whose department may read and modify through the
    connection but wants a person for `files_update_content`, and its run."""
    found = find_plugin("microsoft365", [str(_CAPAS)])
    assert found is not None and found.valid and found.manifest is not None, found
    async with app_session(tenant) as db:
        version = await install_plugin(
            db, tenant_id=tenant, manifest_data=dict(found.manifest), trust_level="first_party"
        )
        await enable_plugin(
            db,
            tenant_id=tenant,
            capa_id=version.capa_id,
            granted_permissions=list(version.permissions),
        )
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={
                "tools": {
                    "microsoft365": {
                        "enabled": True,
                        "read": True,
                        "modify": True,
                        "approval_actions": ["files_update_content"],
                    }
                }
            },
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Erika",
            status="idle",
            narrowing={},
            definition={},
            presentation={},
            runtime_ref=BUILTIN_ISOLATED_RUNTIME_REF,
        )
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="microsoft365",
            transport="stdio",
            server_url="stdio://microsoft365",
            connected=True,
            config={
                "command": "python",
                "args": ["-m", "mcp_bridge"],
                "env": {"GRAPH_ACCESS_TOKEN": "graph-token"},
            },
            scopes={"read": ["files_download", "files_list", "files_search"]},
        )
        db.add_all([agent, conn])
        await db.flush()
        run = await RunRepository(db).create(
            tenant_id=tenant,
            agent_id=agent.id,
            context={
                "task": "Pass den Titel der Präsentation an und leg sie zurück.",
                "mcp_connection_id": str(conn.id),
            },
        )
        return run.id


async def _execute(tenant: uuid.UUID, run_id: uuid.UUID) -> None:
    await execute_run(
        RunMessage(run_id=str(run_id), tenant_id=str(tenant), entry_id="0-0", redelivered=False),
        runtime=DockerIsolatedRuntime(),
    )


async def _card(app_session: AppSessionFactory, tenant: uuid.UUID) -> m.ApprovalRequest:
    async with app_session(tenant) as db:
        return (
            await db.execute(
                select(m.ApprovalRequest).where(
                    m.ApprovalRequest.tenant_id == tenant,
                    m.ApprovalRequest.action_type == "tool_send",
                )
            )
        ).scalar_one()


async def _run_row(app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        return run


async def test_an_office_file_is_fetched_edited_and_put_back_by_reference(
    app_session: AppSessionFactory,
    redis_url: str,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listen, reach = _host_for_containers()
    port = _free_port(listen)
    settings = get_settings()
    monkeypatch.setattr(settings, "capas_path", str(_CAPAS))
    monkeypatch.setattr(settings, "agent_runtime_image", OFFICE_IMAGE)
    monkeypatch.setattr(settings, "agent_runtime_mem_limit", "2g")
    monkeypatch.setattr(settings, "agent_runtime_cpu_limit", 2.0)
    monkeypatch.setattr(settings, "agent_runtime_pids_limit", 512)
    monkeypatch.setattr(settings, "sandbox_user", "")
    monkeypatch.setattr(settings, "agent_runtime_features", ["office"])
    monkeypatch.setattr(settings, "agent_runtime_network", "bridge")
    monkeypatch.setattr(settings, "internal_base_url", f"http://{reach}:{port}")
    monkeypatch.setattr(settings, "preview_render_enabled", True)
    monkeypatch.setattr(settings, "preview_render_timeout_s", 120)
    driver = _CheckoutShell()
    monkeypatch.setattr("oc8.runtime.isolated.get_sandbox_driver", lambda: driver)
    # The card's previews render in the background, as in production.
    from oc8.previews import card

    monkeypatch.setattr(card, "_spawn", card._spawn_task)
    model = _Model()
    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(model.complete)
    )
    deck = _deck()
    graph_api = _Graph(deck)
    _route_bridge(monkeypatch, graph_api)

    tenant = uuid.uuid4()
    run_id = await _agent_and_run(app_session, tenant)

    async with _internal_api(listen, port):
        # Leg 1: fetch, edit, check, put back -- held for a person.
        await _execute(tenant, run_id)

        run = await _run_row(app_session, tenant, run_id)
        assert run.state == RunState.WAITING_FOR_APPROVAL.value, (run.state, run.context)
        leg_one = json.dumps(run.context.get("transcript", []), ensure_ascii=False)

        # The download reached the container at /workspace/input/<name>: the
        # shell's listing and checksum of it, and the workspace the leg saved.
        shell_out = next(
            str(t.get("content"))
            for t in run.context["transcript"]
            if t.get("role") == "tool" and t.get("name") == "run_shell"
        )
        assert "deck.pptx" in shell_out, shell_out
        assert hashlib.sha256(deck).hexdigest() in shell_out, shell_out
        assert "render_check=" in shell_out and "render_check=2" not in shell_out, shell_out
        saved = await load_workspace(tenant_id=tenant, run_id=run_id)
        assert saved is not None and saved.get("input/deck.pptx") == deck
        assert "/workspace/input/deck.pptx" in leg_one

        # The card names the handed-over file by its id, never by a path.
        card_row = await _card(app_session, tenant)
        assert card_row.status == "pending"
        payload = card_row.payload
        assert payload["tool"] == "files_update_content"
        (entry,) = payload["files"]
        file_id = entry["file_id"]
        assert entry["resolved"] is True and entry["name"] == "deck.pptx", entry
        assert entry["mime_type"] == PPTX
        assert payload["arguments"] == {"driveId": DRIVE, "itemId": ITEM, "file": file_id}
        async with app_session(tenant) as db:
            kept = await db.get(m.FileAttachment, uuid.UUID(file_id))
            assert kept is not None
            assert (kept.owner_type, kept.owner_id) == ("agent_run", run_id)
            on_card = await s3.get_object(kept.bucket_key)
        assert on_card != deck and on_card.startswith(b"PK"), "the edited copy"
        assert entry["size"] == len(on_card)

        # oc8 renders the card's previews in the background, in the office image.
        for _ in range(settings.preview_render_timeout_s + 60):
            card_row = await _card(app_session, tenant)
            if "previews" in card_row.payload:
                break
            await asyncio.sleep(1)
        payload = card_row.payload
        assert "previews" in payload, "the render never finished"
        pages = payload["previews"][file_id]
        assert pages, payload.get("preview_notes")
        async with app_session(tenant) as db:
            for page_id in pages:
                page = await db.get(m.FileAttachment, uuid.UUID(page_id))
                assert page is not None and page.content_type == "image/png"
                assert (await s3.get_object(page.bucket_key)).startswith(PNG)

        # A person approves the card through the API; the run is queued again.
        token = get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")
        async with httpx.AsyncClient(base_url=f"http://{listen}:{port}") as api:
            r = await api.post(
                f"/api/v1/approvals/{card_row.id}/decision",
                json={"decision": "approve"},
                headers={"Authorization": f"Bearer {token}"},
            )
        assert r.status_code == 200, r.text
        assert r.json()["resumed"] is True
        assert graph_api.puts == [], "nothing goes out before the approval"

        # Leg 2: the approved call, then the answer.
        await _execute(tenant, run_id)

    run = await _run_row(app_session, tenant, run_id)
    assert run.state == RunState.DONE.value, (run.state, run.context.get("isolated_result"))
    leg_two = json.dumps(run.context.get("transcript", []), ensure_ascii=False)
    # Graph received exactly the bytes of the file the card named.
    assert graph_api.puts == [on_card]
    # Two legs, two containers, both of the office image.
    assert [s.image for s in driver.specs] == [OFFICE_IMAGE, OFFICE_IMAGE]
    # No file travelled through the conversation as base64.
    for text in (leg_one, leg_two):
        assert "content_base64" not in text
        for raw in (deck, on_card):
            assert base64.b64encode(raw)[:64].decode() not in text
