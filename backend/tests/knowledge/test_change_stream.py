"""A connector that can say what changed is synced by its changes.

Content changes re-ingest and are bounded by the connector's content limit.
Access changes and deletions are always applied, past that limit too: a revoke
that waits for a quiet sync is a revoke that does not happen. The sync token is
kept only after a pass that delivered everything, and a connector that cannot
continue from its token gets a full pass instead.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.config import get_settings
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import (
    Attestation,
    DocumentAccess,
    RawDocument,
    ResyncRequired,
    SourceChange,
    SourceListing,
    SyncToken,
    ValidationResult,
)
from oc8.knowledge.ingest import ingest_raw_document, run_source_sync
from oc8.knowledge.tombstone import SOURCE_ABSENT
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

STUB = "test_change_stream"


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


class _StreamStub:
    type_id = STUB
    requires_oauth: str | None = None
    label = "Stub"
    description = "test connector"
    config_schema: dict[str, Any] = {"type": "object", "properties": {}}
    carries_access = True

    def __init__(
        self,
        items: list[Any],
        *,
        limit: int | None = None,
        fail: Exception | None = None,
        full: list[RawDocument] | None = None,
    ) -> None:
        self.items = items
        self.limit = limit
        self.fail = fail
        self.full = full or []
        self.seen_cursors: list[dict[str, Any] | None] = []
        self.fetched = 0
        self.attested = 0

    async def validate(self, config: dict[str, Any], auth: Any = None) -> ValidationResult:
        return ValidationResult(ok=True)

    async def discover(self, config: dict[str, Any], auth: Any = None) -> list[Any]:
        return []

    def content_limit(self, config: dict[str, Any]) -> int | None:
        return self.limit

    async def changes(self, config: dict[str, Any], cursor: Any, auth: Any = None) -> Any:
        self.seen_cursors.append(cursor)
        for item in self.items:
            yield item
        if self.fail is not None:
            raise self.fail

    async def fetch(self, config: dict[str, Any], cursor: Any, auth: Any = None) -> Any:
        self.fetched += 1
        for doc in self.full:
            yield doc

    async def attest_listing(self, config: dict[str, Any], auth: Any = None) -> SourceListing:
        self.attested += 1
        return SourceListing(
            attestation=Attestation.AUTHORITATIVE,
            present_uris=frozenset(d.source_uri for d in self.full),
        )


def _access(*who: str) -> DocumentAccess:
    return DocumentAccess(principals=frozenset(who), complete=True)


def _raw(uri: str, content: str, access: DocumentAccess | None = None) -> RawDocument:
    return RawDocument(
        source_uri=uri,
        title=uri,
        content=content,
        content_type="text/plain",
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        access=access,
    )


async def _setup(db: Any, tenant: uuid.UUID) -> tuple[m.KnowledgeBase, m.DataSource]:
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
        follow_source_access=True,
    )
    db.add_all([kb, ds])
    await db.flush()
    return kb, ds


async def _second_base(db: Any, tenant: uuid.UUID) -> m.KnowledgeBase:
    kb = m.KnowledgeBase(
        tenant_id=tenant, name="KB2", embedding_model="nomic-embed-text", classification="internal"
    )
    db.add(kb)
    await db.flush()
    return kb


async def _access_rows(db: Any, ds: m.DataSource) -> dict[tuple[uuid.UUID, str], list[str]]:
    res = await db.execute(
        select(m.KbDocumentAccess).where(m.KbDocumentAccess.data_source_id == ds.id)
    )
    return {(r.kb_id, r.source_uri): list(r.principals) for r in res.scalars().all()}


async def _chunks(db: Any, kb_id: uuid.UUID, uri: str) -> list[m.KbChunk]:
    res = await db.execute(
        select(m.KbChunk).where(m.KbChunk.kb_id == kb_id, m.KbChunk.source_uri == uri)
    )
    return list(res.scalars().all())


@pytest.fixture(autouse=True)
def _router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())


async def test_change_stream_applies_access_and_deletes_past_max_files(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        kb2 = await _second_base(db, tenant)
        for base in (kb, kb2):
            for uri in ("doc://a", "doc://b"):
                await ingest_raw_document(
                    db,
                    tenant_id=tenant,
                    data_source=ds,
                    kb_id=base.id,
                    raw=_raw(uri, f"text {uri}", _access("p:old")),
                )
        stub = _StreamStub(
            [
                SourceChange(kind="content", source_uri="doc://c", document=_raw("doc://c", "c")),
                # Past the limit of one: deferred, and the token must not be kept.
                SourceChange(kind="content", source_uri="doc://d", document=_raw("doc://d", "d")),
                SourceChange(kind="access", source_uri="doc://a", access=_access("p:new")),
                SourceChange(kind="access", source_uri="doc://ghost", access=_access("p:x")),
                SourceChange(kind="deleted", source_uri="doc://b"),
                SyncToken(value={"next": "t1"}),
            ],
            limit=1,
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)

        assert job.status == "succeeded", job.stats
        assert job.stats["ingested"] == 1
        assert job.stats["access_changed"] == 1
        assert job.stats["deleted"] == 1
        assert job.stats["deferred"] == 1
        assert await _chunks(db, kb.id, "doc://c")
        assert await _chunks(db, kb.id, "doc://d") == []

        rows = await _access_rows(db, ds)
        # The access change reached every base the source feeds ...
        assert rows[(kb.id, "doc://a")] == ["p:new"]
        assert rows[(kb2.id, "doc://a")] == ["p:new"]
        # ... wrote nothing where the document has no live chunks ...
        assert not any(uri == "doc://ghost" for _, uri in rows)
        # ... and the deletion took the document and its access list out of both.
        assert not any(uri == "doc://b" for _, uri in rows)
        for base in (kb, kb2):
            gone = await _chunks(db, base.id, "doc://b")
            assert gone
            assert all(c.deleted_at is not None for c in gone)
            assert {c.deleted_reason for c in gone} == {SOURCE_ABSENT}
            assert all(c.reduced_at is None for c in gone)  # restorable, like an absence

        await db.refresh(ds, ["cursor"])
        assert "sync" not in (ds.cursor or {})


async def test_sync_token_is_kept_only_after_a_complete_pass(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        content = SourceChange(kind="content", source_uri="doc://1", document=_raw("doc://1", "x"))

        broken = _StreamStub([content], fail=RuntimeError("api down"))
        monkeypatch.setitem(registry._CONNECTORS, STUB, broken)
        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert job.status == "failed"
        assert "api down" in job.stats["error"]
        await db.refresh(ds, ["cursor"])
        assert "sync" not in (ds.cursor or {})

        done = _StreamStub([content, SyncToken(value={"next": "t2"})])
        monkeypatch.setitem(registry._CONNECTORS, STUB, done)
        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert job.status == "succeeded", job.stats
        await db.refresh(ds, ["cursor"])
        assert ds.cursor["sync"] == {str(kb.id): {"next": "t2"}}

        again = _StreamStub([SyncToken(value={"next": "t3"})])
        monkeypatch.setitem(registry._CONNECTORS, STUB, again)
        await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        # The connector is handed its own token for this base, not the per-base map.
        assert again.seen_cursors[0]["sync"] == {"next": "t2"}
        await db.refresh(ds, ["cursor"])
        assert ds.cursor["sync"] == {str(kb.id): {"next": "t3"}}

        # Another base fed by the same source starts from no token of its own.
        kb2 = await _second_base(db, tenant)
        other = _StreamStub([SyncToken(value={"next": "k2"})])
        monkeypatch.setitem(registry._CONNECTORS, STUB, other)
        await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb2.id)
        assert "sync" not in other.seen_cursors[0]
        await db.refresh(ds, ["cursor"])
        assert ds.cursor["sync"] == {str(kb.id): {"next": "t3"}, str(kb2.id): {"next": "k2"}}


async def test_resync_required_falls_back_to_a_full_pass(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "knowledge_reconcile_enabled", True, raising=False)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        ds.cursor = {"sync": {str(kb.id): {"next": "stale"}}}
        await db.flush()
        stub = _StreamStub(
            [],
            fail=ResyncRequired("token expired"),
            full=[_raw("doc://full", "everything", _access("p:a"))],
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)

        assert job.status == "succeeded", job.stats
        assert stub.fetched == 1
        assert stub.attested == 1
        assert job.stats["reconcile"] == "observed"
        assert await _chunks(db, kb.id, "doc://full")
        await db.refresh(ds, ["cursor"])
        assert str(kb.id) not in (ds.cursor.get("sync") or {})


async def test_a_stream_without_resync_does_not_list_the_whole_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "knowledge_reconcile_enabled", True, raising=False)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        stub = _StreamStub([SyncToken(value={"next": "t"})])
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)
        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert job.status == "succeeded", job.stats
        assert (stub.fetched, stub.attested) == (0, 0)
        assert job.stats["reconcile"] == "change_stream"


async def test_deleted_change_ignores_a_document_already_gone(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        stub = _StreamStub(
            [SourceChange(kind="deleted", source_uri="doc://never"), SyncToken(value={})]
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)
        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
        assert job.status == "succeeded", job.stats
        assert job.stats["deleted"] == 0


async def test_an_ingest_that_fails_still_applies_the_narrower_access(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        kb2 = await _second_base(db, tenant)
        for base in (kb, kb2):
            await ingest_raw_document(
                db,
                tenant_id=tenant,
                data_source=ds,
                kb_id=base.id,
                raw=_raw("doc://1", "v1", _access("p:wide", "p:narrow")),
            )
        unreadable = RawDocument(
            source_uri="doc://1",
            title="doc://1",
            content="v2",
            content_type="application/x-unreadable",
            content_hash="v2",
            access=_access("p:narrow"),
        )
        stub = _StreamStub(
            [
                SourceChange(kind="content", source_uri="doc://1", document=unreadable),
                SyncToken(value={"next": "t"}),
            ]
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)

        assert job.stats["skipped"] == 1
        rows = await _access_rows(db, ds)
        assert rows[(kb.id, "doc://1")] == ["p:narrow"]
        assert rows[(kb2.id, "doc://1")] == ["p:narrow"]
        # The old generation is still the live one; only its audience narrowed.
        assert [c.content for c in await _chunks(db, kb.id, "doc://1") if c.deleted_at is None]


async def test_deferred_changes_are_ingested_over_successive_runs(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    limit = 2
    uris = [f"doc://{i}" for i in range(2 * limit + 1)]
    last = uris[-1]
    async with app_session(tenant) as db:
        kb, ds = await _setup(db, tenant)
        await ingest_raw_document(
            db,
            tenant_id=tenant,
            data_source=ds,
            kb_id=kb.id,
            raw=_raw(last, "old", _access("p:wide", "p:narrow")),
        )
        # The source re-delivers the same window from the same token every run.
        window = [
            SourceChange(
                kind="content",
                source_uri=uri,
                document=_raw(
                    uri, f"new {uri}", _access("p:narrow") if uri == last else _access("p:a")
                ),
            )
            for uri in uris
        ] + [SyncToken(value={"next": "done"})]

        stored: list[bool] = []
        for run in range(3):
            stub = _StreamStub(list(window), limit=limit)
            monkeypatch.setitem(registry._CONNECTORS, STUB, stub)
            job = await run_source_sync(db, tenant_id=tenant, data_source=ds, kb_id=kb.id)
            assert job.status == "succeeded", job.stats
            if run == 0:
                # The deferred document's narrower list applies at once.
                assert job.stats["deferred"] == len(uris) - limit
                assert (await _access_rows(db, ds))[(kb.id, last)] == ["p:narrow"]
            await db.refresh(ds, ["cursor"])
            stored.append(str(kb.id) in ((ds.cursor or {}).get("sync") or {}))
            if stored[-1]:
                break

        assert stored[-1] is True
        assert stored[:-1] == [False] * (len(stored) - 1)
        for uri in uris:
            live = [c for c in await _chunks(db, kb.id, uri) if c.deleted_at is None]
            assert [c.content for c in live] == [f"new {uri}"]
