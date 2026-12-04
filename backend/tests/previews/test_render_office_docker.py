"""A preview render against a real Docker sandbox running the office image:
a 3-slide deck, a Word document and a workbook each come back as page
images, and a document that links to the outside reaches nothing -- the
sandbox has no network but its loopback, and a listener on the host for
the links' address hears no connection.

Skipped when the office image is not built locally
(`docker build -f backend/Dockerfile.isolated-office -t oc8-agent-isolated-office:dev backend`)."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import uuid
import zipfile
from typing import Any

import docker
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.previews import render_previews
from oc8.previews.render import render_pages, render_spec
from oc8.sandbox import sandbox_session
from oc8.sandbox.docker_driver import DockerSandboxDriver
from oc8.storage.attachments import PPTX_CONTENT_TYPE, store_attachment_bytes
from tests.conftest import AppSessionFactory

OFFICE_IMAGE = "oc8-agent-isolated-office:dev"
PNG = b"\x89PNG\r\n\x1a\n"


def _no_office_image() -> str | None:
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


@pytest.fixture
def office(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "agent_runtime_features", ["office"])
    monkeypatch.setattr(settings, "preview_render_enabled", True)
    monkeypatch.setattr(settings, "agent_runtime_image", OFFICE_IMAGE)
    # The office image's own advice (Dockerfile.isolated-office, DEPLOY.md):
    # LibreOffice needs more than the base runtime's 512m.
    monkeypatch.setattr(settings, "agent_runtime_mem_limit", "1g")
    monkeypatch.setattr(settings, "agent_runtime_pids_limit", 256)
    monkeypatch.setattr(settings, "preview_render_timeout_s", 120)


def _deck(slides: int) -> bytes:
    from pptx import Presentation

    deck = Presentation()
    for n in range(1, slides + 1):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"Slide {n}"
        slide.placeholders[1].text = f"Point {n}"
    buf = io.BytesIO()
    deck.save(buf)
    return buf.getvalue()


def _document(port: int | None = None) -> bytes:
    """A Word document; with `port`, one that points LibreOffice at the
    host in two ways: a linked picture field and a linked image
    relationship."""
    from docx import Document

    doc = Document()
    doc.add_heading("Quarterly report", 0)
    doc.add_paragraph("Revenue went up.")
    buf = io.BytesIO()
    doc.save(buf)
    if port is None:
        return buf.getvalue()
    url = f"http://host.docker.internal:{port}"
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item)
            if item.filename == "word/document.xml":
                field = (
                    "<w:p><w:fldSimple w:instr=' INCLUDEPICTURE \""
                    + url
                    + "/field.png\" \\d '><w:r><w:t>x</w:t></w:r></w:fldSimple></w:p>"
                    '<w:p><w:r><w:pict><v:shape xmlns:v="urn:schemas-microsoft-com:vml" '
                    'style="width:10pt;height:10pt"><v:imagedata '
                    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
                    'r:id="rIdOut"/></v:shape></w:pict></w:r></w:p>'
                )
                data = data.replace(b"<w:sectPr", field.encode() + b"<w:sectPr", 1)
            if item.filename == "word/_rels/document.xml.rels":
                data = data.replace(
                    b"</Relationships>",
                    (
                        '<Relationship Id="rIdOut" Type="http://schemas.openxmlformats.org/'
                        f'officeDocument/2006/relationships/image" Target="{url}/linked.png" '
                        'TargetMode="External"/></Relationships>'
                    ).encode(),
                )
            dst.writestr(item, data)
    return out.getvalue()


def _workbook() -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"], ws["B1"] = "Region", "Revenue"
    ws["A2"], ws["B2"] = "North", 1200
    ws["A3"], ws["B3"] = "South", "=B2*2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def _render(raw: bytes, ext: str) -> list[bytes]:
    return await render_pages(
        raw,
        ext,
        max_pages=3,
        tenant_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        driver=DockerSandboxDriver(),
    )


async def test_a_three_slide_deck_gives_three_pages(office: None) -> None:
    pages = await _render(_deck(3), "pptx")

    assert len(pages) == 3
    assert all(page.startswith(PNG) for page in pages)
    assert len(set(pages)) == 3


async def test_a_document_and_a_workbook_give_pages(office: None) -> None:
    doc = await _render(_document(), "docx")
    book = await _render(_workbook(), "xlsx")

    assert len(doc) >= 1 and all(p.startswith(PNG) for p in doc)
    assert len(book) >= 1 and all(p.startswith(PNG) for p in book)


async def test_a_document_that_links_out_reaches_nothing(office: None) -> None:
    heard: list[Any] = []

    async def _listen(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        heard.append(writer.get_extra_info("peername"))
        writer.close()

    server = await asyncio.start_server(_listen, "0.0.0.0", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        pages = await _render(_document(port), "docx")
        await asyncio.sleep(0.5)
    finally:
        server.close()
        await server.wait_closed()

    assert pages and all(p.startswith(PNG) for p in pages)
    assert heard == []


async def test_the_render_sandbox_has_no_route_out(office: None) -> None:
    """No route at all, and no interface up but the loopback (the kernel's
    idle tunnel stubs, `tunl0`/`ip6tnl0`, stay down)."""
    spec = dataclasses.replace(
        render_spec(b"x", "pdf", max_pages=1, tenant_id=uuid.uuid4(), run_id=None),
        command=[
            "sh",
            "-c",
            "echo routes=$(tail -n +2 /proc/net/route | wc -l); "
            "for i in /sys/class/net/*; do "
            'echo "$(basename $i)=$(cat $i/operstate)"; done',
        ],
    )
    driver = DockerSandboxDriver()
    async with sandbox_session(spec, driver=driver) as (drv, handle):
        assert await drv.wait(handle, timeout_s=60) == 0
        lines = (await drv.logs(handle)).split()

    assert "routes=0" in lines
    up = [line.split("=")[0] for line in lines if line.endswith("=up")]
    assert up == []
    assert any(line.startswith("lo=") for line in lines)


async def test_a_deck_is_rendered_and_kept_as_files_of_its_run(
    app_session: AppSessionFactory, minio_url: str, office: None
) -> None:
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
            raw=_deck(3),
            content_type=PPTX_CONTENT_TYPE,
        )
        run_id, deck_id = run.id, deck.id

    async with app_session(tenant) as db:
        result = await render_previews(
            db, tenant_id=tenant, attachment_id=deck_id, driver=DockerSandboxDriver()
        )

    assert result.note is None, result.note
    assert len(result.previews) == 3
    async with app_session(tenant) as db:
        rows = (
            (
                await db.execute(
                    select(m.FileAttachment).where(m.FileAttachment.id.in_(result.previews))
                )
            )
            .scalars()
            .all()
        )
    assert {(r.owner_type, r.owner_id, r.content_type) for r in rows} == {
        ("agent_run", run_id, "image/png")
    }
