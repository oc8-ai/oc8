"""The nightly access sweep: every stored document's access list read again.

A sharing change is not in the change stream, so a revoke for someone without a
live check reaches the base only through this sweep. It applies each list like
the stream applies an access change -- in full only where the base holds the
version the list was read for, else narrowing -- and hides what it could not
read. It never deletes: deletion belongs to the change stream and reconcile.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import DocumentAccess, RawDocument, ValidationResult
from oc8.knowledge.ingest import (
    ACCESS_SWEEP_JOB,
    hold_source_access,
    ingest_raw_document,
    run_access_sweep,
)
from oc8.knowledge.worker import ingest_job
from oc8.models.knowledge import EMBED_DIM
from oc8.runtime.queue import RunMessage
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

STUB = "test_access_sweep"


class _FakeEmbedRouter:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return [1.0] * EMBED_DIM


class _SweepStub:
    type_id = STUB
    requires_oauth: str | None = None
    label = "Stub"
    description = "test connector"
    config_schema: dict[str, Any] = {"type": "object", "properties": {}}
    carries_access = True

    def __init__(
        self,
        answers: dict[str, tuple[DocumentAccess, str | None]],
        *,
        fail_after: int | None = None,
    ) -> None:
        self.answers = answers
        self.fail_after = fail_after
        self.asked: list[list[str]] = []

    async def validate(self, config: dict[str, Any], auth: Any = None) -> ValidationResult:
        return ValidationResult(ok=True)

    async def discover(self, config: dict[str, Any], auth: Any = None) -> list[Any]:
        return []

    async def fetch(self, config: dict[str, Any], cursor: Any, auth: Any = None) -> Any:
        return
        yield

    async def sweep_access(self, config: dict[str, Any], auth: Any, uris: list[str]) -> Any:
        self.asked.append(list(uris))
        for n, uri in enumerate(uris):
            if self.fail_after is not None and n >= self.fail_after:
                raise RuntimeError("graph down")
            if uri in self.answers:
                access, digest = self.answers[uri]
                yield uri, access, digest


def _access(*who: str) -> DocumentAccess:
    return DocumentAccess(principals=frozenset(who), complete=True)


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _raw(uri: str, content: str, access: DocumentAccess | None) -> RawDocument:
    return RawDocument(
        source_uri=uri,
        title=uri,
        content=content,
        content_type="text/plain",
        content_hash=_hash(content),
        access=access,
    )


async def _setup(db: Any, tenant: uuid.UUID, *, bases: int = 1) -> tuple[list[Any], m.DataSource]:
    db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
    await db.flush()
    kbs = [
        m.KnowledgeBase(
            tenant_id=tenant,
            name=f"KB{n}",
            embedding_model="nomic-embed-text",
            classification="internal",
        )
        for n in range(bases)
    ]
    ds = m.DataSource(
        tenant_id=tenant,
        connector_type=STUB,
        name="src",
        config={},
        connected=True,
        follow_source_access=True,
    )
    db.add_all([*kbs, ds])
    await db.flush()
    return kbs, ds


async def _ingest(
    db: Any,
    tenant: uuid.UUID,
    ds: Any,
    kb: Any,
    uri: str,
    content: str,
    access: DocumentAccess | None,
) -> None:
    await ingest_raw_document(
        db, tenant_id=tenant, data_source=ds, kb_id=kb.id, raw=_raw(uri, content, access)
    )


async def _rows(db: Any, ds: Any) -> dict[tuple[uuid.UUID, str], tuple[list[str], bool]]:
    res = await db.execute(
        select(m.KbDocumentAccess)
        .where(m.KbDocumentAccess.data_source_id == ds.id)
        .execution_options(populate_existing=True)
    )
    return {(r.kb_id, r.source_uri): (sorted(r.principals), r.complete) for r in res.scalars()}


@pytest.fixture(autouse=True)
def _router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.knowledge.ingest.get_model_router", lambda: _FakeEmbedRouter())


async def test_sweep_applies_a_revoked_grant(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice", "p:bob"))
        # The same version as before: a sharing change, not an edit.
        stub = _SweepStub({"doc://a": (_access("p:alice"), _hash("alpha"))})
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        report = await run_access_sweep(db, ds)

        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)
        assert report.swept == 1
        assert report.narrowed == 1
        assert report.widened == 0
        assert report.errors == 0


async def test_sweep_hides_a_document_it_could_not_read(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not yielded (gone, unreadable): hidden in every base, never deleted."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb, kb2), ds = await _setup(db, tenant, bases=2)
        for base in (kb, kb2):
            await _ingest(db, tenant, ds, base, "doc://a", "alpha", _access("p:alice"))
            await _ingest(db, tenant, ds, base, "doc://gone", "beta", _access("p:alice"))
        stub = _SweepStub({"doc://a": (_access("p:alice"), _hash("alpha"))})
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        report = await run_access_sweep(db, ds)

        rows = await _rows(db, ds)
        for base in (kb, kb2):
            assert rows[(base.id, "doc://a")] == (["p:alice"], True)
            assert rows[(base.id, "doc://gone")][1] is False
        assert report.hidden_missing == 1
        chunks = (
            (await db.execute(select(m.KbChunk).where(m.KbChunk.source_uri == "doc://gone")))
            .scalars()
            .all()
        )
        assert chunks and all(c.deleted_at is None for c in chunks)


async def test_sweep_widens_only_the_held_version(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice"))

        # A wider list read for a NEWER version the base does not hold yet.
        newer = _SweepStub({"doc://a": (_access("p:alice", "p:bob"), _hash("alpha v2"))})
        monkeypatch.setitem(registry._CONNECTORS, STUB, newer)
        report = await run_access_sweep(db, ds)
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)
        assert report.widened == 0

        # No version at all: narrowing only, too.
        unknown = _SweepStub({"doc://a": (_access("p:alice", "p:bob"), None)})
        monkeypatch.setitem(registry._CONNECTORS, STUB, unknown)
        await run_access_sweep(db, ds)
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)

        # The version the base holds: the list applies in full.
        held = _SweepStub({"doc://a": (_access("p:alice", "p:bob"), _hash("alpha"))})
        monkeypatch.setitem(registry._CONNECTORS, STUB, held)
        report = await run_access_sweep(db, ds)
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice", "p:bob"], True)
        assert report.widened == 1


async def test_sweep_asks_for_every_live_document_and_gives_a_row_to_one_without(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The URIs come from the live chunks of every base, not from the access
    rows: a document ingested before the source followed access gets one."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb, kb2), ds = await _setup(db, tenant, bases=2)
        ds.follow_source_access = False
        await _ingest(db, tenant, ds, kb, "doc://old", "old", None)
        await _ingest(db, tenant, ds, kb2, "doc://other", "other", None)
        ds.follow_source_access = True
        await db.flush()
        assert await _rows(db, ds) == {}
        stub = _SweepStub(
            {
                "doc://old": (_access("p:alice"), _hash("old")),
                "doc://other": (_access("p:bob"), _hash("other")),
            }
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        await run_access_sweep(db, ds)

        assert sorted(stub.asked[0]) == ["doc://old", "doc://other"]
        rows = await _rows(db, ds)
        assert rows[(kb.id, "doc://old")] == (["p:alice"], True)
        assert rows[(kb2.id, "doc://other")] == (["p:bob"], True)


async def test_a_failed_sweep_keeps_what_it_applied_and_hides_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice", "p:bob"))
        await _ingest(db, tenant, ds, kb, "doc://b", "beta", _access("p:alice", "p:bob"))
        stub = _SweepStub(
            {
                "doc://a": (_access("p:alice"), _hash("alpha")),
                "doc://b": (_access("p:alice"), _hash("beta")),
            },
            fail_after=1,
        )
        monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

        report = await run_access_sweep(db, ds)

        rows = await _rows(db, ds)
        first, second = sorted(stub.asked[0])
        assert rows[(kb.id, first)] == (["p:alice"], True)
        # Not reached before the failure: neither applied nor hidden.
        assert rows[(kb.id, second)] == (["p:alice", "p:bob"], True)
        assert report.errors == 1
        assert report.error is not None and "graph down" in report.error
        assert report.hidden_missing == 0


async def test_sweep_waits_for_a_running_sync_of_the_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync holds the source's access lock for its whole transaction; the
    sweep applies only once it has it, so their writes to one access row never
    interleave."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice", "p:bob"))
    stub = _SweepStub({"doc://a": (_access("p:alice"), _hash("alpha"))})
    monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

    async with app_session(tenant) as syncing:
        await hold_source_access(syncing, ds.id, exclusive=False)
        async with app_session(tenant) as sweeping:
            await sweeping.execute(text("SET LOCAL lock_timeout = '300ms'"))
            source = await sweeping.get(m.DataSource, ds.id)
            with pytest.raises(Exception, match="lock timeout"):
                await run_access_sweep(sweeping, source)
            await sweeping.rollback()

    async with app_session(tenant) as db:
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice", "p:bob"], True)
        source = await db.get(m.DataSource, ds.id)
        await run_access_sweep(db, source)
    async with app_session(tenant) as db:
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)


async def test_worker_runs_a_queued_sweep_job(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice", "p:bob"))
        job = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            kb_id=None,
            status="queued",
            stats={"kind": ACCESS_SWEEP_JOB},
        )
        db.add(job)
        await db.flush()
        job_id = job.id
    stub = _SweepStub({"doc://a": (_access("p:alice"), _hash("alpha"))})
    monkeypatch.setitem(registry._CONNECTORS, STUB, stub)

    await ingest_job(
        RunMessage(run_id=str(job_id), tenant_id=str(tenant), entry_id="1-0", redelivered=False)
    )

    async with app_session(tenant) as db:
        done = await db.get(m.IngestionJob, job_id)
        assert done is not None
        assert done.status == "succeeded", done.stats
        assert done.stats["kind"] == ACCESS_SWEEP_JOB
        assert done.stats["swept"] == 1
        assert done.stats["narrowed"] == 1
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)


async def test_worker_fails_a_sweep_job_whose_connector_failed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        (kb,), ds = await _setup(db, tenant)
        await _ingest(db, tenant, ds, kb, "doc://a", "alpha", _access("p:alice"))
        job = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            status="queued",
            stats={"kind": ACCESS_SWEEP_JOB},
        )
        db.add(job)
        await db.flush()
        job_id = job.id
    monkeypatch.setitem(registry._CONNECTORS, STUB, _SweepStub({}, fail_after=0))

    await ingest_job(
        RunMessage(run_id=str(job_id), tenant_id=str(tenant), entry_id="1-0", redelivered=False)
    )

    async with app_session(tenant) as db:
        done = await db.get(m.IngestionJob, job_id)
        assert done is not None
        assert done.status == "failed"
        assert "graph down" in done.stats["error"]
        # A failed sweep hides nothing it did not read.
        assert (await _rows(db, ds))[(kb.id, "doc://a")] == (["p:alice"], True)
