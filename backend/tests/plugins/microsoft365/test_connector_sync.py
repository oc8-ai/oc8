"""The Microsoft 365 connector's own output, synced by core into a real database.

Graph is faked with an httpx MockTransport; everything after the connector --
`run_source_sync`, ingestion, the stored access lists -- is the real thing. It
pins what the connector's unit tests cannot: that what it hands over is
something core can ingest (an Office file read to text must not be handed on
as an Office file), and that a version it cannot read still narrows access.
"""

from __future__ import annotations

import base64
import io
import json
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.knowledge.connectors import registry
from oc8.knowledge.ingest import run_source_sync
from oc8.models.knowledge import EMBED_DIM
from oc8.oauth import http as oauth_http
from tests.conftest import AppSessionFactory

PLUGIN_ROOT = Path(__file__).resolve().parents[4] / "capas" / "microsoft365"


def _evict() -> None:
    """Generic package names are shared by every plugin: evict on both sides
    of the import, so neither a sibling's copy answers it nor ours outlives it."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from connector.connector import Microsoft365FilesConnector  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio

GRAPH = "https://graph.microsoft.com/v1.0"
TYPE_ID = "microsoft365_files"
TID = "11111111-1111-1111-1111-111111111111"
ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
BOB = "bbbbbbbb-0000-0000-0000-000000000002"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
FIRST_LINK = f"{GRAPH}/drives/d1/root/delta?token=first"


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class _FakeAuth:
    async def token(self, scope: str | None = None) -> str:
        return _jwt({"tid": TID})

    async def secret(self, ref: str) -> str:
        raise AssertionError(ref)

    async def credential(self, credential_id: str, field_key: str) -> str:
        raise AssertionError(credential_id)


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


def _docx(*paragraphs: str) -> bytes:
    import docx

    doc = docx.Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


@pytest.fixture(autouse=True)
def _wiring(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())
    monkeypatch.setattr("oc8.knowledge.ingest.SourceAuthContext", lambda *a, **k: _FakeAuth())
    monkeypatch.setitem(registry._CONNECTORS, TYPE_ID, Microsoft365FilesConnector())
    yield
    oauth_http.set_transport_override(None)


def _item(item_id: str, version: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "name": f"{item_id}.docx",
        "cTag": f"c-{version}",
        "file": {"mimeType": DOCX, "hashes": {"quickXorHash": version}},
        "parentReference": {"driveId": "d1"},
    }


async def test_office_files_ingest_and_an_unreadable_version_narrows_access(
    app_session: AppSessionFactory,
) -> None:
    # Phase 1: both files readable and shared with Alice and Bob.
    # Phase 2: the stored delta link has expired, so core runs the full pass;
    # report.docx has a new version that cannot be read, now shared with Alice
    # alone (and with a newcomer, who must not reach the old text).
    state: dict[str, Any] = {"phase": 1}
    readable = _docx("Quarterly plan for the northern region.")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        phase = state["phase"]
        if url == FIRST_LINK:
            return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
        if url == f"{GRAPH}/drives/d1/root/delta":
            report = _item("report", "v1" if phase == 1 else "v2")
            return httpx.Response(
                200,
                json={"value": [_item("plan", "p1"), report], "@odata.deltaLink": FIRST_LINK},
            )
        if url.endswith("/permissions"):
            if phase == 2 and "/items/report/" in url:
                who = [ALICE, "cccccccc-0000-0000-0000-000000000003"]
            else:
                who = [ALICE, BOB]
            return httpx.Response(
                200, json={"value": [{"grantedToV2": {"user": {"id": oid}}} for oid in who]}
            )
        if url.endswith("/items/plan/content"):
            return httpx.Response(200, content=readable)
        if url.endswith("/items/report/content"):
            body = readable if phase == 1 else b"not a zip archive"
            return httpx.Response(200, content=body)
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
        await db.flush()
        kb = m.KnowledgeBase(
            tenant_id=tenant,
            name="KB",
            embedding_model="nomic-embed-text",
            classification="internal",
        )
        ds = m.DataSource(
            tenant_id=tenant,
            connector_type=TYPE_ID,
            name="sharepoint",
            config={"driveIds": ["d1"]},
            connected=True,
            follow_source_access=True,
        )
        db.add_all([kb, ds])
        await db.flush()

        first = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert first.status == "succeeded", first.stats
        assert first.stats["ingested"] == 2, first.stats
        assert first.stats["skipped"] == 0, first.stats

        state["phase"] = 2
        second = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert second.status == "succeeded", second.stats
        assert second.stats["sync_token"] == "dropped"

        chunks = (
            (
                await db.execute(
                    select(m.KbChunk).where(
                        m.KbChunk.kb_id == kb.id, m.KbChunk.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        live = {c.source_uri: c.content for c in chunks}
        plan = f"{GRAPH}/drives/d1/items/plan"
        report = f"{GRAPH}/drives/d1/items/report"
        # The readable DOCX arrived as its text.
        assert "Quarterly plan for the northern region." in live[plan]
        # The unreadable new version left the old text live ...
        assert "Quarterly plan" in live[report]

        rows = (
            (
                await db.execute(
                    select(m.KbDocumentAccess).where(m.KbDocumentAccess.data_source_id == ds.id)
                )
            )
            .scalars()
            .all()
        )
        access = {r.source_uri: (sorted(r.principals), r.complete) for r in rows}
        assert access[plan] == (sorted([f"ms:user:{ALICE}", f"ms:user:{BOB}"]), True)
        # ... but its audience lost Bob, and the newcomer never reached it.
        assert access[report] == ([f"ms:user:{ALICE}"], True)


async def test_only_what_core_will_ingest_is_downloaded(app_session: AppSessionFactory) -> None:
    """A stream without a token walks the whole drive, and with more files
    than `maxFiles` the token is held, so every run walks it again. An
    unchanged file must cost neither a download nor a permission read, a
    deferred one neither; a changed one is read once."""
    reads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{GRAPH}/drives/d1/root/delta":
            items = []
            for item_id in ("a", "b", "c"):
                item = _item(item_id, f"{item_id}1")
                item["file"]["mimeType"] = "text/plain"
                items.append(item)
            return httpx.Response(200, json={"value": items, "@odata.deltaLink": FIRST_LINK})
        if url.endswith("/permissions"):
            reads.append(url.rsplit("/items/", 1)[1])
            return httpx.Response(200, json={"value": [{"grantedToV2": {"user": {"id": ALICE}}}]})
        if url.endswith("/content"):
            reads.append(url.rsplit("/items/", 1)[1])
            return httpx.Response(200, content=b"text of " + url.encode())
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
        await db.flush()
        kb = m.KnowledgeBase(
            tenant_id=tenant,
            name="KB",
            embedding_model="nomic-embed-text",
            classification="internal",
        )
        ds = m.DataSource(
            tenant_id=tenant,
            connector_type=TYPE_ID,
            name="sharepoint",
            config={"driveIds": ["d1"], "maxFiles": 1},
            connected=True,
            follow_source_access=True,
        )
        db.add_all([kb, ds])
        await db.flush()

        first = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert first.status == "succeeded", first.stats
        assert (first.stats["ingested"], first.stats["deferred"]) == (1, 2), first.stats
        assert first.stats["sync_token"] == "held"
        assert reads == ["a/content", "a/permissions"]

        reads.clear()
        second = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert second.status == "succeeded", second.stats
        assert (
            second.stats["unchanged"],
            second.stats["ingested"],
            second.stats["deferred"],
        ) == (1, 1, 1), second.stats
        assert reads == ["b/content", "b/permissions"]
