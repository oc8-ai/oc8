"""A preview render, with the sandbox driver faked: what goes into the
sandbox, what comes back out, and that every failure is a note."""

from __future__ import annotations

import asyncio
import contextlib
import io
import tarfile
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.previews import card as preview_card
from oc8.previews.render import RENDER_ROOT, render_pages
from oc8.sandbox.types import SandboxError, SandboxHandle, SandboxSpec
from oc8.storage.attachments import PPTX_CONTENT_TYPE, store_attachment_bytes
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

PNG = b"\x89PNG\r\n\x1a\n"
DECK = b"PK\x03\x04 a deck \x00" * 64


def _tar(entries: dict[str, bytes], *, links: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


def _pages(n: int) -> dict[str, bytes]:
    return {f"page-{i}.png": PNG + f"page {i}".encode() for i in range(1, n + 1)}


class FakeDriver:
    """The sandbox as a render sees it, recording what it was asked."""

    def __init__(
        self, *, archive: bytes | None = None, exit_code: int = 0, hang: bool = False
    ) -> None:
        self.archive = archive if archive is not None else _tar(_pages(3))
        self.exit_code = exit_code
        self.hang = hang
        self.spec: SandboxSpec | None = None
        self.read: list[tuple[str, int | None]] = []
        self.torn_down = False

    async def provision(self, spec: SandboxSpec) -> SandboxHandle:
        self.spec = spec
        return SandboxHandle(container_id="c1", image=spec.image)

    async def wait(self, handle: SandboxHandle, timeout_s: float = 600.0) -> int:
        if self.hang:
            await asyncio.sleep(3600)
        return self.exit_code

    async def get_archive(
        self, handle: SandboxHandle, path: str, *, max_bytes: int | None = None
    ) -> bytes:
        self.read.append((path, max_bytes))
        return self.archive

    async def teardown(self, handle: SandboxHandle) -> None:
        self.torn_down = True


@pytest.fixture
def office(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "agent_runtime_features", ["office"])
    monkeypatch.setattr(settings, "preview_render_enabled", True)
    monkeypatch.setattr(settings, "agent_runtime_image", "oc8-agent-isolated-office:test")


async def _render(driver: FakeDriver, ext: str = "pptx", max_pages: int = 3) -> list[bytes]:
    return await render_pages(
        DECK,
        ext,
        max_pages=max_pages,
        tenant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        driver=driver,  # type: ignore[arg-type]
    )


# --- the sandbox ------------------------------------------------------------------


async def test_the_seed_holds_the_file_and_nothing_else(office: None) -> None:
    driver = FakeDriver()

    await _render(driver)

    assert driver.spec is not None
    with tarfile.open(fileobj=io.BytesIO(driver.spec.seed or b""), mode="r:") as tar:
        files = {
            member.name: tar.extractfile(member).read()  # type: ignore[union-attr]
            for member in tar
            if member.isfile()
        }
    assert files == {"render/in/document.pptx": DECK}


async def test_the_sandbox_has_no_network_and_no_credential(office: None) -> None:
    driver = FakeDriver()

    await _render(driver)

    spec = driver.spec
    assert spec is not None
    assert spec.network_disabled is True
    assert spec.network is None
    assert spec.egress == "none"
    assert spec.mounts == []
    assert set(spec.env) == {"HOME", "TMPDIR", "SAL_USE_VCLPLUGIN"}
    assert spec.cap_drop == ["ALL"]
    settings = get_settings()
    assert spec.image == settings.agent_runtime_image
    assert (spec.mem_limit, spec.cpu_limit, spec.pids_limit) == (
        settings.agent_runtime_mem_limit,
        settings.agent_runtime_cpu_limit,
        settings.agent_runtime_pids_limit,
    )
    assert [s.path for s in spec.scratch] == [RENDER_ROOT]
    assert driver.torn_down


async def test_the_command_converts_with_the_hardened_profile(office: None) -> None:
    driver = FakeDriver()

    await _render(driver)

    assert driver.spec is not None
    script = driver.spec.command[-1]
    assert "-env:UserInstallation=file:///render/profile" in script
    assert "ooInetHTTPProxyName" in script and "127.0.0.1" in script
    assert "--headless" in script and "--convert-to pdf" in script
    assert "pdftoppm -png -r 60 -f 1 -l 3 work/document.pdf out/page" in script
    assert driver.read == [(f"{RENDER_ROOT}/out", driver.read[0][1])]


async def test_a_pdf_goes_straight_to_the_page_images(office: None) -> None:
    driver = FakeDriver()

    await _render(driver, ext="pdf")

    assert driver.spec is not None
    script = driver.spec.command[-1]
    assert "soffice" not in script.replace("registrymodifications", "")
    assert "pdftoppm -png -r 60" in script


async def test_the_pages_come_back_in_order_and_at_most_so_many(office: None) -> None:
    pages = _pages(5)
    driver = FakeDriver(archive=_tar(dict(reversed(list(pages.items())))))

    got = await _render(driver, max_pages=3)

    assert got == [pages["page-1.png"], pages["page-2.png"], pages["page-3.png"]]


async def test_what_is_not_a_page_image_is_left_out(office: None) -> None:
    archive = _tar(
        {
            "page-1.png": PNG + b"one",
            "page-2.png": b"<svg onload=alert(1)>",
            "notes.txt": b"hello",
            "sub/page-3.png": PNG + b"nested",
        },
        links={"page-4.png": "/etc/passwd"},
    )
    driver = FakeDriver(archive=archive)

    assert await _render(driver) == [PNG + b"one"]


async def test_a_render_that_hangs_times_out(office: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "preview_render_timeout_s", 1)
    driver = FakeDriver(hang=True)

    with pytest.raises(TimeoutError):
        await _render(driver)
    assert driver.torn_down


async def test_a_render_that_fails_raises_for_the_caller_to_note(office: None) -> None:
    driver = FakeDriver(exit_code=1)

    with pytest.raises(SandboxError):
        await _render(driver)
    assert driver.torn_down


# --- a card's previews: stored, or a note ------------------------------------------------


async def _deck_of_a_run(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="Erika")
        db.add(agent)
        await db.flush()
        run = m.AgentRun(tenant_id=tenant, agent_id=agent.id, state="running", context={})
        db.add(run)
        await db.flush()
        deck = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run.id,
            filename="deck.pptx",
            raw=DECK,
            content_type=PPTX_CONTENT_TYPE,
        )
        return tenant, run.id, deck.id


async def _preview(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    tenant: uuid.UUID,
    file_id: uuid.UUID,
    driver: Any,
) -> tuple[list[uuid.UUID], str | None]:
    """`(pages, note)` of `file_id` on a pending card, rendered the way a
    held call's card is (`card.fill_previews`), in the sandbox `driver`."""
    real_render = preview_card.render_source

    async def _in_driver(source: Any, **kwargs: Any) -> Any:
        return await real_render(source, driver=driver, **kwargs)

    monkeypatch.setattr(preview_card, "render_source", _in_driver)
    async with app_session(tenant) as db:
        row = await db.get(m.FileAttachment, file_id)
        assert row is not None
        run = await db.get(m.AgentRun, row.owner_id)
        assert run is not None
        approval = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=run.agent_id,
            action_type="tool_send",
            title="replace the deck",
            payload={"run_id": str(run.id)},
            status="pending",
        )
        db.add(approval)
        await db.flush()
        approval_id, run_id = approval.id, run.id
    await preview_card.fill_previews(
        tenant_id=tenant, approval_id=approval_id, file_ids=[file_id], run_id=run_id
    )
    async with app_session(tenant) as db:
        done = await db.get(m.ApprovalRequest, approval_id)
        assert done is not None
        payload = done.payload
    pages = [uuid.UUID(p) for p in payload["previews"][str(file_id)]]
    return pages, payload["preview_notes"].get(str(file_id))


async def test_the_pages_are_kept_as_files_of_the_run(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, run_id, deck_id = await _deck_of_a_run(app_session)

    pages, note = await _preview(app_session, monkeypatch, tenant, deck_id, FakeDriver())

    assert note is None
    assert len(pages) == 3
    async with app_session(tenant) as db:
        rows = {
            row.id: row
            for row in (
                await db.execute(select(m.FileAttachment).where(m.FileAttachment.id.in_(pages)))
            )
            .scalars()
            .all()
        }
    assert [rows[i].filename for i in pages] == [
        "preview-1.png",
        "preview-2.png",
        "preview-3.png",
    ]
    assert {(r.owner_type, r.owner_id, r.content_type) for r in rows.values()} == {
        ("agent_run", run_id, "image/png")
    }


async def test_a_timeout_is_a_note(
    app_session: AppSessionFactory,
    minio_url: str,
    office: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "preview_render_timeout_s", 1)
    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)

    result = await _preview(app_session, monkeypatch, tenant, deck_id, FakeDriver(hang=True))

    assert result == ([], "Rendering took longer than 1 s.")


async def test_a_hostile_file_that_breaks_the_render_is_a_note(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)
    # What comes back from a document built to hurt: a link out of the
    # archive, a name climbing out of it.
    hostile = _tar({"../escape.png": PNG}, links={"page-1.png": "/etc/shadow"})

    result = await _preview(app_session, monkeypatch, tenant, deck_id, FakeDriver(archive=hostile))

    assert result == ([], "The file could not be rendered.")


async def test_a_crashed_render_is_a_note(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)

    result = await _preview(app_session, monkeypatch, tenant, deck_id, FakeDriver(exit_code=137))

    assert result == ([], "The file could not be rendered.")


async def test_without_the_office_feature_nothing_is_rendered(
    app_session: AppSessionFactory, minio_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "agent_runtime_features", [])
    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)
    driver = FakeDriver()

    result = await _preview(app_session, monkeypatch, tenant, deck_id, driver)

    assert result == ([], "This deployment's runtime image cannot render documents.")
    assert driver.spec is None


async def test_switched_off_nothing_is_rendered(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "preview_render_enabled", False)
    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)
    driver = FakeDriver()

    result = await _preview(app_session, monkeypatch, tenant, deck_id, driver)

    assert result == ([], "Previews are switched off.")
    assert driver.spec is None


async def test_a_type_without_a_preview_is_not_rendered(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, run_id, _deck_id = await _deck_of_a_run(app_session)
    async with app_session(tenant) as db:
        text = await store_attachment_bytes(
            db,
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run_id,
            filename="notes.txt",
            raw=b"hello",
            content_type="text/plain",
        )
    driver = FakeDriver()

    result = await _preview(app_session, monkeypatch, tenant, text.id, driver)

    assert result == ([], "There is no preview for this type of file.")
    assert driver.spec is None


async def test_no_database_session_is_open_while_the_sandbox_runs(
    app_session: AppSessionFactory, minio_url: str, office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.db import session as db_session

    tenant, _run_id, deck_id = await _deck_of_a_run(app_session)
    open_now = 0
    seen: list[int] = []
    real_session = db_session.tenant_session

    @contextlib.asynccontextmanager
    async def _counted(tid: uuid.UUID) -> AsyncIterator[Any]:
        nonlocal open_now
        open_now += 1
        try:
            async with real_session(tid) as db:
                yield db
        finally:
            open_now -= 1

    class _Watching(FakeDriver):
        async def wait(self, handle: SandboxHandle, timeout_s: float = 600.0) -> int:
            seen.append(open_now)
            return await super().wait(handle, timeout_s)

    monkeypatch.setattr(db_session, "tenant_session", _counted)
    pages, _note = await _preview(app_session, monkeypatch, tenant, deck_id, _Watching())

    assert len(pages) == 3
    assert seen == [0]


async def test_a_third_render_waits_for_a_free_slot(
    office: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "preview_render_concurrency", 2)
    release = asyncio.Event()
    running: list[int] = []

    class _Gated(FakeDriver):
        async def wait(self, handle: SandboxHandle, timeout_s: float = 600.0) -> int:
            running.append(1)
            await release.wait()
            return 0

    drivers = [_Gated() for _ in range(3)]
    tasks = [asyncio.create_task(_render(d)) for d in drivers]
    for _ in range(50):
        await asyncio.sleep(0)
    assert len(running) == 2
    assert sum(d.spec is not None for d in drivers) == 2

    release.set()
    results = await asyncio.gather(*tasks)

    assert len(running) == 3
    assert all(len(pages) == 3 for pages in results)
