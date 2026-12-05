"""A connector hands each document's access list to ingestion, and core stores it.

The access row travels with the chunks: same transaction, same document key, and
it goes away whenever the document does. A source that follows access but gets
nothing for a document stores that document hidden (`complete=False`), never open.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import DocumentAccess, RawDocument, ValidationResult
from oc8.knowledge.ingest import ingest_raw_document, run_source_sync
from oc8.knowledge.tombstone import OPERATOR_DELETE, tombstone_document, tombstone_source
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

STUB = "test_ingest_access"


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


class _Stub:
    type_id = STUB
    requires_oauth: str | None = None
    label = "Stub"
    description = "test connector"
    config_schema: dict[str, Any] = {"type": "object", "properties": {}}
    carries_access = True

    def __init__(self, docs: list[RawDocument]) -> None:
        self.docs = docs

    async def validate(self, config: dict[str, Any], auth: Any = None) -> ValidationResult:
        return ValidationResult(ok=True)

    async def discover(self, config: dict[str, Any], auth: Any = None) -> list[Any]:
        return []

    async def fetch(self, config: dict[str, Any], cursor: Any, auth: Any = None) -> Any:
        for doc in self.docs:
            yield doc


def _raw(uri: str, content: str, access: DocumentAccess | None = None) -> RawDocument:
    return RawDocument(
        source_uri=uri,
        title=uri,
        content=content,
        content_type="text/plain",
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        access=access,
    )


async def _setup(
    db: Any, tenant: uuid.UUID, *, follow: bool
) -> tuple[m.KnowledgeBase, m.DataSource]:
    db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
    await db.flush()
    kb = m.KnowledgeBase(
        tenant_id=tenant, name="KB", embedding_model="nomic-embed-text", classification="internal"
    )
    ds = m.DataSource(
        tenant_id=tenant,
        connector_type=STUB,
        name="src",
        config={},
        connected=True,
        follow_source_access=follow,
    )
    db.add_all([kb, ds])
    await db.flush()
    return kb, ds


async def _rows(db: Any, kb_id: uuid.UUID) -> list[m.KbDocumentAccess]:
    res = await db.execute(select(m.KbDocumentAccess).where(m.KbDocumentAccess.kb_id == kb_id))
    return list(res.scalars().all())


@pytest.fixture(autouse=True)
def _router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())


async def test_ingested_document_gets_its_access_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        access = DocumentAccess(principals=frozenset({"p:a", "p:b"}), complete=True)
        await ingest_raw_document(
            db, tenant_id=tenant, data_source=ds, kb_id=kb.id, raw=_raw("doc://1", "hello", access)
        )
        (row,) = await _rows(db, kb.id)
        assert (row.data_source_id, row.source_uri) == (ds.id, "doc://1")
        assert sorted(row.principals) == ["p:a", "p:b"]
        assert row.complete is True
        assert row.updated_at is not None


async def test_reingest_replaces_the_access_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        for content, who in (("v1", "p:a"), ("v2", "p:z")):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=kb.id,
                raw=_raw("doc://1", content, DocumentAccess(frozenset({who}), True)),
            )
        (row,) = await _rows(db, kb.id)
        assert row.principals == ["p:z"]


async def test_document_without_access_on_a_following_source_is_stored_hidden(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        monkeypatch.setitem(registry._CONNECTORS, STUB, _Stub([_raw("doc://1", "no list")]))
        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        (row,) = await _rows(db, kb.id)
        assert row.complete is False
        assert row.principals == []
        assert job.stats["access_missing"] == 1


async def test_source_not_following_access_writes_no_rows(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=False)
        await ingest_raw_document(
            db,
            tenant_id=tenant,
            data_source=ds,
            kb_id=kb.id,
            raw=_raw("doc://1", "hello", DocumentAccess(frozenset({"p:a"}), True)),
        )
        await ingest_raw_document(
            db, tenant_id=tenant, data_source=ds, kb_id=kb.id, raw=_raw("doc://2", "bye")
        )
        assert await _rows(db, kb.id) == []


async def test_tombstoned_document_loses_its_access_row(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        for uri in ("doc://1", "doc://2"):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=kb.id,
                raw=_raw(uri, f"text {uri}", DocumentAccess(frozenset({"p:a"}), True)),
            )
        await tombstone_document(
            db,
            tenant_id=tenant,
            kb_id=kb.id,
            data_source_id=ds.id,
            source_uri="doc://1",
            reason=OPERATOR_DELETE,
            reduce_now=True,
            now=dt.datetime.now(tz=dt.UTC),
        )
        assert [r.source_uri for r in await _rows(db, kb.id)] == ["doc://2"]


async def test_deleting_a_source_deletes_its_access_rows(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        other = m.DataSource(
            tenant_id=tenant,
            connector_type=STUB,
            name="other",
            config={},
            connected=True,
            follow_source_access=True,
        )
        db.add(other)
        await db.flush()
        for src in (ds, other):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=src,
                kb_id=kb.id,
                raw=_raw("doc://1", f"text {src.id}", DocumentAccess(frozenset({"p:a"}), True)),
            )
        await tombstone_source(db, tenant_id=tenant, data_source=ds, now=dt.datetime.now(tz=dt.UTC))
        assert [r.data_source_id for r in await _rows(db, kb.id)] == [other.id]


async def test_one_access_row_per_knowledge_base(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        kb2 = m.KnowledgeBase(
            tenant_id=tenant,
            name="KB2",
            embedding_model="nomic-embed-text",
            classification="internal",
        )
        db.add(kb2)
        await db.flush()
        for k in (kb, kb2):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=k.id,
                raw=_raw("doc://1", "same", DocumentAccess(frozenset({"p:a"}), True)),
            )
        assert {r.kb_id for r in await _rows(db, kb.id)} == {kb.id}
        assert {r.kb_id for r in await _rows(db, kb2.id)} == {kb2.id}


async def test_reingest_with_no_text_still_narrows_the_access_row(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        for content, who in (("v1 text", {"p:a", "p:b"}), ("", {"p:a"})):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=kb.id,
                raw=_raw("doc://1", content, DocumentAccess(frozenset(who), True)),
            )
        (row,) = await _rows(db, kb.id)
        assert row.principals == ["p:a"]


async def test_reingest_with_no_text_does_not_widen_the_access_row(
    app_session: AppSessionFactory,
) -> None:
    """The old generation stays live when the new version has no text, so the
    new version's wider list must not reach it."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant, follow=True)
        for content, who in (("v1 text", {"p:a"}), ("", {"p:a", "p:wide"})):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=kb.id,
                raw=_raw("doc://1", content, DocumentAccess(frozenset(who), True)),
            )
        (row,) = await _rows(db, kb.id)
        assert row.principals == ["p:a"]
