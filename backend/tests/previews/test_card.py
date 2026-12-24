"""The files on the card of a held upload, and their previews.

A held `files_update_content(file=...)` card names every file it would send
(`payload.files`) the moment it is raised, unresolved references included;
the previews are rendered after the card is committed, in the background,
and written onto the card only while it is still pending.
`GET /files/{id}/preview` serves those images, and nothing else, to the
people who may see the run."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Callable, Coroutine
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.previews import card as preview_card
from oc8.storage.attachments import store_attachment_bytes
from tests.api.test_internal_agent import _post_tool
from tests.api.test_internal_agent_put_back import DECK, _held_by_name_run, _post_file
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n page"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
Job = Callable[[], Coroutine[Any, Any, None]]


@pytest.fixture
def office(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "agent_runtime_features", ["office"])
    monkeypatch.setattr(get_settings(), "preview_render_enabled", True)


@pytest.fixture
def jobs(monkeypatch: pytest.MonkeyPatch) -> list[Job]:
    spawned: list[Job] = []
    monkeypatch.setattr(preview_card, "_spawn", spawned.append)
    return spawned


def _renders(monkeypatch: pytest.MonkeyPatch, result: list[bytes] | str) -> list[uuid.UUID]:
    """Stand in for the sandbox: every render gives `result`."""
    asked: list[uuid.UUID] = []

    async def _render(source: Any, *, tenant_id: uuid.UUID, attachment_id: uuid.UUID) -> Any:
        asked.append(attachment_id)
        return result

    monkeypatch.setattr(preview_card, "render_source", _render)
    return asked


async def _approval(app_session: AppSessionFactory, tenant: uuid.UUID) -> m.ApprovalRequest:
    async with app_session(tenant) as db:
        return (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalar_one()


async def _pngs(app_session: AppSessionFactory, tenant: uuid.UUID) -> int:
    async with app_session(tenant) as db:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(m.FileAttachment)
                    .where(
                        m.FileAttachment.tenant_id == tenant,
                        m.FileAttachment.content_type == "image/png",
                    )
                )
            ).scalar_one()
        )


async def _held_upload(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    file_arguments: list[list[str]] | None = None,
    arguments: dict[str, Any] | None = None,
) -> tuple[uuid.UUID, uuid.UUID, str]:
    """A run whose `files_update_content(itemId, file, ...)` is held, with
    the deck it names. Returns (tenant, run, deck file id)."""
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, [])
    if file_arguments is not None:
        async with app_session(tenant) as db:
            run = await db.get(m.AgentRun, run_id)
            assert run is not None
            schema = {**run.context["tool_schemas"][0], "file_arguments": file_arguments}
            run.context = {
                **run.context,
                "tool_schemas": [schema],
                "tool_file_arguments": {"files_update_content": file_arguments},
                "tool_file_connections": ["odoo"],
            }
    _, held = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "files_update_content",
        arguments or {"itemId": "01ABC", "file": "deck.pptx"},
    )
    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    return tenant, run_id, held["file_id"]


def _deck_entry(file_id: str) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "name": "deck.pptx",
        "size": len(DECK),
        "mime_type": PPTX,
        "resolved": True,
    }


async def test_a_held_upload_names_its_file_and_gets_its_preview_later(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    tenant, _run_id, file_id = await _held_upload(app_session, monkeypatch)

    approval = await _approval(app_session, tenant)
    assert approval.payload["files"] == [_deck_entry(file_id)]
    assert approval.payload["file_target"] == "itemId: 01ABC"
    # Raised without waiting: the preview is not there yet.
    assert "previews" not in approval.payload
    assert len(jobs) == 1

    asked = _renders(monkeypatch, [PNG, PNG])
    await jobs[0]()

    assert asked == [uuid.UUID(file_id)]
    approval = await _approval(app_session, tenant)
    assert len(approval.payload["previews"][file_id]) == 2
    assert approval.payload["preview_notes"] == {}
    # Everything else on the card is as it was raised.
    assert approval.payload["arguments"] == {"itemId": "01ABC", "file": file_id}
    assert approval.payload["files"] == [_deck_entry(file_id)]
    assert approval.status == "pending"


async def test_a_failed_render_leaves_a_note(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    tenant, _run_id, file_id = await _held_upload(app_session, monkeypatch)
    _renders(monkeypatch, "The file could not be rendered.")

    await jobs[0]()

    approval = await _approval(app_session, tenant)
    assert approval.payload["previews"] == {file_id: []}
    assert approval.payload["preview_notes"] == {file_id: "The file could not be rendered."}


async def test_a_card_decided_while_rendering_stays_as_decided_and_keeps_no_pages(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    tenant, _run_id, _file_id = await _held_upload(app_session, monkeypatch)
    approval = await _approval(app_session, tenant)

    async def _render(source: Any, **kwargs: Any) -> list[bytes]:
        # Somebody rejects the card while it renders.
        async with app_session(tenant) as other:
            row = await other.get(m.ApprovalRequest, approval.id)
            assert row is not None
            row.status = "rejected"
            row.decided_at = dt.datetime.now(tz=dt.UTC)
        return [PNG]

    monkeypatch.setattr(preview_card, "render_source", _render)
    await jobs[0]()

    after = await _approval(app_session, tenant)
    assert after.status == "rejected"
    assert after.payload == approval.payload
    assert await _pngs(app_session, tenant) == 0


async def test_a_raiser_never_waits_for_a_render_that_hangs(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
) -> None:
    """The real `_spawn`: the render runs as a task of its own, and the
    held call's answer comes back while it still hangs."""
    import asyncio

    started = asyncio.Event()

    async def _render(source: Any, **kwargs: Any) -> list[bytes]:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    monkeypatch.setattr(preview_card, "_spawn", preview_card._spawn_task)
    monkeypatch.setattr(preview_card, "render_source", _render)

    tenant, _run_id, _file_id = await asyncio.wait_for(
        _held_upload(app_session, monkeypatch), timeout=60
    )

    await asyncio.wait_for(started.wait(), timeout=10)
    assert "previews" not in (await _approval(app_session, tenant)).payload
    for task in list(preview_card._jobs):
        task.cancel()


async def test_without_the_office_feature_the_card_says_so_at_once(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    jobs: list[Job],
) -> None:
    monkeypatch.setattr(get_settings(), "agent_runtime_features", [])

    tenant, _run_id, file_id = await _held_upload(app_session, monkeypatch)

    (entry,) = (await _approval(app_session, tenant)).payload["files"]
    assert entry["file_id"] == file_id
    assert entry["previews"] == []
    assert entry["preview_note"] == "This deployment's runtime image cannot render documents."
    assert jobs == []


async def _two_file_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, str, str]:
    """A held call naming two decks of its run. Returns (tenant, deck id,
    older deck id)."""
    tenant, agent_id, run_id = await _held_by_name_run(app_session, monkeypatch, [])
    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None
        schema = {**run.context["tool_schemas"][0], "file_arguments": [["file"], ["extra"]]}
        run.context = {
            **run.context,
            "tool_schemas": [schema],
            "tool_file_arguments": {"files_update_content": [["file"], ["extra"]]},
            "tool_file_connections": ["odoo"],
        }
    _, deck = await _post_file(tenant, agent_id, run_id, "/workspace/output/deck.pptx", DECK)
    _, older = await _post_file(tenant, agent_id, run_id, "/workspace/output/older.pptx", DECK[1:])
    code, body = await _post_tool(
        tenant,
        agent_id,
        run_id,
        "files_update_content",
        {"itemId": "01ABC", "file": "deck.pptx", "extra": older["file_id"]},
    )
    assert (code, body["status"]) == (200, "waiting_for_approval"), body
    return tenant, deck["file_id"], older["file_id"]


async def test_every_file_of_a_call_is_on_its_card(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    """Two files of the run: both are on the card, and both are rendered."""
    tenant, deck_id, older_id = await _two_file_card(app_session, monkeypatch)

    payload = (await _approval(app_session, tenant)).payload
    assert payload["files"] == [
        _deck_entry(deck_id),
        {**_deck_entry(older_id), "name": "older.pptx", "size": len(DECK) - 1},
    ]
    asked = _renders(monkeypatch, [PNG])
    await jobs[0]()
    assert asked == [uuid.UUID(deck_id), uuid.UUID(older_id)]


async def test_a_file_that_cannot_be_read_costs_only_its_own_preview(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    tenant, deck_id, older_id = await _two_file_card(app_session, monkeypatch)
    _renders(monkeypatch, [PNG])
    real_load = preview_card.load_source

    async def _load(db: Any, *, attachment_id: uuid.UUID, **kwargs: Any) -> Any:
        if attachment_id == uuid.UUID(deck_id):
            raise ConnectionError("the object store is gone")
        return await real_load(db, attachment_id=attachment_id, **kwargs)

    monkeypatch.setattr(preview_card, "load_source", _load)
    await jobs[0]()

    payload = (await _approval(app_session, tenant)).payload
    assert payload["previews"][deck_id] == []
    assert payload["preview_notes"] == {deck_id: "The file could not be read."}
    assert len(payload["previews"][older_id]) == 1


async def test_a_preview_that_cannot_be_stored_costs_only_its_own_file(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    tenant, deck_id, older_id = await _two_file_card(app_session, monkeypatch)
    _renders(monkeypatch, [PNG, PNG])
    real_store = preview_card.store_pages
    calls = 0

    async def _store(db: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            # One page kept, then the store fails: none of this file's stay.
            await real_store(db, **{**kwargs, "images": kwargs["images"][:1]})
            raise ConnectionError("the object store is gone")
        return await real_store(db, **kwargs)

    monkeypatch.setattr(preview_card, "store_pages", _store)
    await jobs[0]()

    payload = (await _approval(app_session, tenant)).payload
    assert payload["previews"][deck_id] == []
    assert payload["preview_notes"] == {deck_id: "The preview could not be stored."}
    assert len(payload["previews"][older_id]) == 2
    assert await _pngs(app_session, tenant) == 2


async def test_a_reference_that_does_not_resolve_is_on_the_card_as_such(
    app_session: AppSessionFactory, minio_url: str, office: None
) -> None:
    """A call is refused before it is held when a reference does not resolve
    (`refuse_unresolved_files`); should one still reach a card -- its file
    gone meanwhile -- the card names it as not resolved, never leaves it out."""
    from oc8.agent.run_files import RunFiles
    from oc8.previews.card import held_file_terms

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="Erika")
        db.add(agent)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()
        deck = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run.id,
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )
        foreign = str(uuid.uuid4())
        terms = await held_file_terms(
            db,
            files=RunFiles.of(run),
            arguments={"itemId": "01ABC", "file": str(deck.id), "extra": foreign},
            paths=[("file",), ("extra",)],
        )

    assert terms["files"] == [
        _deck_entry(str(deck.id)),
        {"reference": foreign, "resolved": False},
    ]


# --- the card, read -----------------------------------------------------------------


async def test_the_card_dto_carries_the_files_and_their_previews(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    from oc8.api.v1._serializers import approval_to_dto

    tenant, _run_id, file_id = await _held_upload(app_session, monkeypatch)

    pending = approval_to_dto(await _approval(app_session, tenant)).model_dump(by_alias=True)
    assert pending["heldFiles"] == [
        {
            "resolved": True,
            "fileId": file_id,
            "reference": "",
            "name": "deck.pptx",
            "size": len(DECK),
            "mimeType": PPTX,
            "previews": None,
            "previewNote": None,
        }
    ]
    assert pending["heldTarget"] == "itemId: 01ABC"

    _renders(monkeypatch, [PNG])
    await jobs[0]()

    done = approval_to_dto(await _approval(app_session, tenant)).model_dump(by_alias=True)
    (shown,) = done["heldFiles"]
    assert len(shown["previews"]) == 1
    assert shown["previewNote"] is None


async def test_a_preview_that_never_came_is_reported_as_not_finished(
    app_session: AppSessionFactory,
    minio_url: str,
    monkeypatch: pytest.MonkeyPatch,
    office: None,
    jobs: list[Job],
) -> None:
    """A restart or a lost task: the card does not say "preparing" for ever."""
    from oc8.api.v1._serializers import approval_to_dto

    tenant, _run_id, _file_id = await _held_upload(app_session, monkeypatch)
    approval = await _approval(app_session, tenant)

    fresh = approval_to_dto(approval).model_dump(by_alias=True)["heldFiles"][0]
    assert (fresh["previews"], fresh["previewNote"]) == (None, None)

    late = get_settings().preview_render_timeout_s + 121
    approval.created_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(seconds=late)
    stale = approval_to_dto(approval).model_dump(by_alias=True)["heldFiles"][0]
    assert (stale["previews"], stale["previewNote"]) == ([], "The preview was not finished.")


# --- GET /files/{id}/preview --------------------------------------------------------


def _headers(tenant: uuid.UUID, subject: str = "admin", role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _get(path: str, headers: dict[str, str]) -> Any:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.get(path, headers=headers)


async def _card_with_preview(
    app_session: AppSessionFactory, tenant: uuid.UUID, run_id: uuid.UUID, agent_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    """A run's card listing one preview, and an image of the same run that
    no card lists (the agent wrote it). Returns (preview, other image)."""
    async with app_session(tenant) as db:
        preview = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run_id,
            filename="preview-1.png",
            raw=PNG,
            content_type="image/png",
        )
        own = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run_id,
            filename="preview-2.png",
            raw=PNG,
            content_type="image/png",
        )
        db.add(
            m.ApprovalRequest(
                tenant_id=tenant,
                agent_id=agent_id,
                action_type="tool_send",
                title="t",
                payload={"run_id": str(run_id), "previews": {str(uuid.uuid4()): [str(preview.id)]}},
                status="pending",
            )
        )
        return preview.id, own.id


async def test_the_preview_route_serves_only_preview_images_inline(
    app_session: AppSessionFactory, minio_url: str
) -> None:
    from tests.api.test_internal_agent import _mcp_backed_run

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        deck = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run_id,
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )
    preview_id, own_id = await _card_with_preview(app_session, tenant, run_id, agent_id)

    ok = await _get(f"/api/v1/files/{preview_id}/preview", _headers(tenant))
    assert ok.status_code == 200, ok.text
    assert ok.content == PNG
    assert ok.headers["content-type"] == "image/png"
    assert ok.headers["content-disposition"] == "inline"
    assert ok.headers["x-content-type-options"] == "nosniff"

    missing = await _get(f"/api/v1/files/{uuid.uuid4()}/preview", _headers(tenant))
    for other in (own_id, deck.id):
        refused = await _get(f"/api/v1/files/{other}/preview", _headers(tenant))
        assert refused.status_code == 404
        assert refused.json() == missing.json()
    # Another tenant's admin sees nothing either.
    foreign = await _get(f"/api/v1/files/{preview_id}/preview", _headers(uuid.uuid4()))
    assert foreign.status_code == 404


async def test_the_preview_route_follows_the_run_rule(
    app_session: AppSessionFactory, minio_url: str
) -> None:
    """A seat that sees the agent but may not see its runs gets nothing."""
    from tests.api.test_runs_follow_agent_visibility import _office

    office = await _office(app_session)
    preview_id, _ = await _card_with_preview(
        app_session, office.tenant, office.sales_run, office.sales_agent
    )

    seat = _headers(office.tenant, office.sales_seat, role="member")
    refused = await _get(f"/api/v1/files/{preview_id}/preview", seat)
    assert refused.status_code == 404, refused.text
    allowed = await _get(f"/api/v1/files/{preview_id}/preview", _headers(office.tenant))
    assert allowed.status_code == 200, allowed.text


async def test_the_in_process_engine_puts_the_file_on_its_card(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    minio_url: str,
    office: None,
    jobs: list[Job],
) -> None:
    """A run without a container holds the same card: the file it names,
    and a render that starts once the card is committed."""
    from oc8.agent import run_agent
    from oc8.modelrouter import NeutralTool, ToolCall
    from tests.agent.test_engine_parallel_reads import (
        _fixture,
        _RecordingServer,
        _ScriptedStream,
        _StubSession,
        _turn,
    )

    tenant = uuid.uuid4()
    recorder = _RecordingServer()

    class _FileSession(_StubSession):
        def __init__(self) -> None:
            super().__init__(recorder, [])
            self.tools = [
                NeutralTool(
                    name="replace_file",
                    description="Replace a file.",
                    parameters={
                        "type": "object",
                        "properties": {"itemId": {"type": "string"}, "file": {"type": "string"}},
                    },
                    file_arguments=(("file",),),
                )
            ]

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", lambda *a, **k: _FileSession())
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn(
                    "",
                    ToolCall(
                        id="c1",
                        name="replace_file",
                        arguments={"itemId": "01ABC", "file": "deck.pptx"},
                    ),
                )
            ]
        ),
    )
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["replace_file"]},
            destructive_tools=["replace_file"],
            approval_templates={"replace_file": "Replace the file?"},
        )
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()
        kept = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run.id,
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX,
        )
        agent_id, conn_id, run_id = agent.id, conn.id, run.id
    async with app_session(tenant) as db:
        agent_row = await db.get(m.Agent, agent_id)
        conn_row = await db.get(m.McpConnection, conn_id)
        assert agent_row is not None and conn_row is not None
        result = await run_agent(
            db,
            agent=agent_row,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn_row,
            run_id=run_id,
        )

    assert result.status == "waiting_for_approval"
    approval = await _approval(app_session, tenant)
    assert approval.payload["files"] == [_deck_entry(str(kept.id))]
    assert approval.payload["file_target"] == "itemId: 01ABC"
    assert len(jobs) == 1


@pytest.mark.parametrize("reference", ["/workspace/output/deck.pptx", "another run's file"])
async def test_the_in_process_engine_refuses_an_unresolvable_file_unheld(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    minio_url: str,
    office: None,
    jobs: list[Job],
    reference: str,
) -> None:
    """A reference that resolves to no file of the run -- a workspace path
    (an in-process run has no shell to hand it over), another run's id --
    is refused before the call is decided: no card, no call, and the model
    reads why."""
    from oc8.agent import run_agent
    from oc8.modelrouter import NeutralTool, ToolCall
    from tests.agent.test_engine_parallel_reads import (
        _fixture,
        _RecordingServer,
        _ScriptedStream,
        _StubSession,
        _turn,
    )

    tenant = uuid.uuid4()
    recorder = _RecordingServer()
    if reference != "/workspace/output/deck.pptx":
        async with app_session(tenant) as db:
            other = await store_attachment_bytes(
                db,
                tenant_id=tenant,
                owner_type="agent_run",
                owner_id=uuid.uuid4(),
                filename="deck.pptx",
                raw=DECK,
                content_type=PPTX,
            )
        reference = str(other.id)

    class _FileSession(_StubSession):
        def __init__(self) -> None:
            super().__init__(recorder, [])
            self.tools = [
                NeutralTool(
                    name="replace_file",
                    description="Replace a file.",
                    parameters={
                        "type": "object",
                        "properties": {"itemId": {"type": "string"}, "file": {"type": "string"}},
                    },
                    file_arguments=(("file",),),
                )
            ]

    class _Seeing(_ScriptedStream):
        seen: list[str] = []

        def __call__(self, *args: Any, **kw: Any) -> Any:
            self.seen.append(repr((args, kw)))
            return super().__call__(*args, **kw)

    stream = _Seeing(
        [
            _turn(
                "",
                ToolCall(
                    id="c1", name="replace_file", arguments={"itemId": "01ABC", "file": reference}
                ),
            ),
            _turn("done"),
        ]
    )
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", lambda *a, **k: _FileSession())
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    async with app_session(tenant) as db:
        agent, conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": [], "modify": ["replace_file"]},
            destructive_tools=["replace_file"],
            approval_templates={"replace_file": "Replace the file?"},
        )
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
        )
        db.add(run)
        await db.flush()
        agent_id, conn_id, run_id = agent.id, conn.id, run.id
    async with app_session(tenant) as db:
        agent_row = await db.get(m.Agent, agent_id)
        conn_row = await db.get(m.McpConnection, conn_id)
        assert agent_row is not None and conn_row is not None
        result = await run_agent(
            db,
            agent=agent_row,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn_row,
            run_id=run_id,
        )

    assert result.status != "waiting_for_approval"
    async with app_session(tenant) as db:
        assert (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalars().all() == []
    assert recorder.calls == []
    assert jobs == []
    assert "pass the file id from the approval" in stream.seen[-1]
