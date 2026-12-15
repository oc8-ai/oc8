# backend/src/oc8/knowledge/ingest.py
"""Document ingestion pipeline (§11.1, minimal real loop): extract -> chunk
-> embed -> store. Upload connector only (text/markdown/PDF via pypdf); no
OCR, no OAuth connectors, no async queue — ingestion runs synchronously
inside the upload request. See
docs/superpowers/specs/2026-07-16-knowledge-rag-design.md for what's
deliberately deferred."""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.config import get_settings
from oc8.db.session import tenant_session
from oc8.knowledge.chunks import live_chunks, live_source_uris
from oc8.knowledge.connectors.base import (
    AuthContext,
    Connector,
    ConnectorError,
    DocumentAccess,
    RawDocument,
    ResyncRequired,
    SourceChange,
    SyncToken,
)
from oc8.knowledge.connectors.context import SourceAuthContext
from oc8.knowledge.connectors.registry import resolve_connector
from oc8.knowledge.connectors.report import (
    MAX_REASONS,
    MAX_TEXT,
    SyncReport,
    collect_sync_report,
    resume_sync_report,
)
from oc8.knowledge.connectors.report import OTHER as OTHER_REASON
from oc8.knowledge.embedding_policy import require_local_reason, strictest
from oc8.knowledge.reconcile import observe_listing
from oc8.knowledge.scope_prune import apply_scope_change
from oc8.knowledge.tombstone import (
    SOURCE_ABSENT,
    SUPERSEDED,
    recompute_freshness,
    suppressed_uris,
    tombstone_document,
)
from oc8.modelrouter import EmbeddingUnavailable, get_model_router
from oc8.models.knowledge import EMBED_DIM, JOB_TRIGGER_MANUAL
from oc8.observability import record_ingestion_job

logger = logging.getLogger(__name__)

MAX_DOCUMENT_LENGTH = 200_000
#: A change stream may delete at most this many documents of a base in one pass
#: before the vanish ratio is asked at all (`_deletion_hold`).
_STREAM_DELETE_MIN_DOCUMENTS = 10
CHUNK_SIZE = 1000
CHUNK_OVERLAP = 100


class IngestionError(RuntimeError):
    """A document could not be ingested.

    `transient` says the refusal is not the document's fault -- the embedder is
    unavailable or its vectors do not fit this deployment -- so the same
    document would go in once that is fixed. Anything else (too large, an
    unsupported type, an unreadable file) is permanent: delivering it again
    changes nothing.
    """

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class KnowledgeBaseNotFoundError(IngestionError):
    pass


def chunk_text(
    text: str, *, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP
) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    chunks: list[str] = []
    start = 0
    while start < len(stripped):
        end = min(start + chunk_size, len(stripped))
        chunks.append(stripped[start:end])
        if end == len(stripped):
            break
        start = end - overlap
    return chunks


class _HtmlTextExtractor(HTMLParser):
    """Dependency-free tag stripper: collect visible text, skip script/style."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})

    def __init__(self) -> None:
        super().__init__()
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        return " ".join(part.strip() for part in self._parts if part.strip())


def extract_text(*, content: str, content_type: str) -> str:
    if content_type in ("text/plain", "text/markdown"):
        return content.strip()
    if content_type == "text/html":
        parser = _HtmlTextExtractor()
        parser.feed(content)
        parser.close()
        return parser.get_text().strip()
    if content_type == "application/pdf":
        try:
            raw = base64.b64decode(content)
            reader = PdfReader(io.BytesIO(raw))
            pages = [page.extract_text() or "" for page in reader.pages]
        except (PdfReadError, ValueError) as exc:
            raise IngestionError(f"failed to parse PDF: {exc}") from exc
        return "\n\n".join(pages).strip()
    if content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        import docx

        try:
            raw = base64.b64decode(content)
            doc = docx.Document(io.BytesIO(raw))
            text = "\n".join(p.text for p in doc.paragraphs if p.text)
        except Exception as exc:  # python-docx raises assorted zip/xml errors on garbage input
            raise IngestionError(f"failed to parse DOCX: {exc}") from exc
        return text.strip()
    if content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
        import openpyxl

        try:
            raw = base64.b64decode(content)
            wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
            lines = []
            for sheet in wb.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    cells = [str(c) for c in row if c is not None]
                    if cells:
                        lines.append(" | ".join(cells))
        except Exception as exc:
            raise IngestionError(f"failed to parse XLSX: {exc}") from exc
        return "\n".join(lines).strip()
    if content_type == "application/vnd.openxmlformats-officedocument.presentationml.presentation":
        import pptx

        try:
            raw = base64.b64decode(content)
            deck = pptx.Presentation(io.BytesIO(raw))
            slides = []
            for number, slide in enumerate(deck.slides, start=1):
                texts = [
                    shape.text_frame.text
                    for shape in slide.shapes
                    if shape.has_text_frame and shape.text_frame.text.strip()
                ]
                if texts:
                    slides.append(f"Slide {number}:\n" + "\n".join(texts))
        except Exception as exc:  # python-pptx raises assorted zip/xml errors on garbage input
            raise IngestionError(f"failed to parse PPTX: {exc}") from exc
        return "\n\n".join(slides).strip()
    if content_type == "text/csv":
        import csv as csv_module

        try:
            reader = csv_module.reader(io.StringIO(content))
            lines = [" | ".join(row) for row in reader if row]
        except csv_module.Error as exc:
            raise IngestionError(f"failed to parse CSV: {exc}") from exc
        return "\n".join(lines).strip()
    raise IngestionError(f"unsupported content_type: {content_type!r}")


async def _supersede_previous_generation(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    data_source: m.DataSource,
    kb_id: uuid.UUID,
    source_uri: str,
) -> None:
    """Take the generation this re-ingest replaces out of retrieval.

    Unconditional, per amendment A3: there is no `knowledge_supersede_enabled`
    and none should be added. Until this existed, an edited document ingested as
    a second document and its previous version stayed retrievable beside it for
    ever, so the agent answered from both with no way to tell which was current.
    That is a live defect rather than a new capability, and a flag defaulting off
    would leave it in place. The tombstone retains content and embedding for the
    grace window, so the repo's default-off habit for destructive switches
    applies to the REDUCTION that follows, not to this.

    The adoption UPDATE first: a chunk written before 0045 carries no provenance,
    and narrowing the tombstone to this source would walk straight past it,
    leaving the legacy generation live beside the new one for ever. A re-ingest
    of the same URI into the same base by this source is the evidence that
    authorises the attribution.
    """
    await db.execute(
        update(m.KbChunk)
        .where(
            m.KbChunk.tenant_id == tenant_id,
            m.KbChunk.kb_id == kb_id,
            m.KbChunk.source_uri == source_uri,
            m.KbChunk.data_source_id.is_(None),
            m.KbChunk.deleted_at.is_(None),
        )
        .values(data_source_id=data_source.id)
    )
    await tombstone_document(
        db,
        tenant_id=tenant_id,
        kb_id=kb_id,
        data_source_id=data_source.id,
        source_uri=source_uri,
        reason=SUPERSEDED,
        reduce_now=False,
        now=datetime.now(tz=UTC),
    )


async def write_document_access(
    db: AsyncSession,
    *,
    data_source: m.DataSource,
    kb_id: uuid.UUID,
    source_uri: str,
    access: DocumentAccess | None,
) -> None:
    """Store who may read this document, when its source is set to follow access.

    An upsert on the document's key. A source that does not follow access gets no
    row at all. One that does and was handed nothing stores the document hidden
    (`complete=False`, no principals) -- never open. Flush-only, in the caller's
    transaction, so the row lands or fails with the chunks it describes.
    """
    if not data_source.follow_source_access:
        return
    principals = sorted(access.principals) if access is not None else []
    complete = access.complete if access is not None else False
    values = {
        "tenant_id": data_source.tenant_id,
        "kb_id": kb_id,
        "data_source_id": data_source.id,
        "source_uri": source_uri,
        "principals": principals,
        "complete": complete,
        # The database clock at the moment of the write (not `now()`, the
        # transaction's start): an access sweep compares it with its own start,
        # read from the same clock (`AccessRead.started`).
        "updated_at": func.clock_timestamp(),
    }
    stmt = pg_insert(m.KbDocumentAccess).values(id=uuid.uuid4(), **values)
    await db.execute(
        stmt.on_conflict_do_update(
            constraint="uq_kb_document_access_document",
            set_={k: stmt.excluded[k] for k in ("principals", "complete", "updated_at")},
        )
    )


async def ingest_raw_document(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    data_source: m.DataSource,
    kb_id: uuid.UUID,
    raw: RawDocument,
    max_chars: int | None = None,
    require_embeddings: bool = False,
    require_local: str | None = None,
) -> int:
    """Connector-agnostic ingestion tail: extract -> chunk -> embed -> store.

    Returns the number of chunks written. add/flush only, never commits
    (tenant isolation is a transaction-local Postgres GUC, so a mid-service
    commit would drop the RLS binding). The caller owns the surrounding
    IngestionJob and freshness bookkeeping.

    `data_source` is finally load-bearing: every chunk records which source
    produced it. Without that column a chunk has no identity beyond its URI, and
    nothing about it can ever be reconciled against what its source still holds.

    Everything that can refuse this document -- an unsupported content type, an
    unparseable PDF, an embedding of the wrong width -- happens BEFORE the
    previous generation is touched. That ordering is the safety property: a
    document whose upstream version became unreadable must leave its old chunks
    exactly where they were.

    `max_chars` refuses a document whose extracted text is longer (a chat file's
    own ceiling, `chat_file_max_chars`). `require_embeddings` refuses the
    document when any chunk gets no vector -- the model is down or the embedding
    policy keeps the text off it -- instead of storing it unembedded for a later
    re-embed: a chat file that cannot be searched now is handed to the model
    inline instead. Both refuse with `IngestionError`, before anything is written.
    `require_local` is the caller's own reason the text may only be embedded
    locally (a chat file of an agent on a local model), on top of the base's
    and the label's.
    """
    extracted = extract_text(content=raw.content, content_type=raw.content_type)
    if max_chars is not None and len(extracted) > max_chars:
        raise IngestionError(f"document exceeds {max_chars} characters")
    chunks = chunk_text(extracted)
    router = get_model_router()
    metadata = dict(raw.metadata)
    # The knowledge base's own choice at creation time, not the deployment-wide
    # default -- an operator who picked "local/bge-large" for its data-locality
    # promise must actually get bge-large, not whatever OC8_DEFAULT_EMBEDDING_MODEL
    # happens to be pointed at.
    kb = await db.get(m.KnowledgeBase, kb_id)
    embedding_model = (
        kb.embedding_model if kb is not None else get_settings().default_embedding_model
    )
    # The strictest label on the way in -- base or source -- travels with every
    # chunk, so retrieval's classification_rule sees it, and decides whether a
    # cloud embedding model may see this text at all.
    classification = strictest(
        kb.classification if kb is not None else None, data_source.classification
    )
    require_local = require_local_reason(kb=kb, classification=classification) or require_local
    embeddings: list[list[float] | None] = []
    unavailable: str | None = None
    for chunk in chunks:
        try:
            embeddings.append(
                check_embedding_fits(
                    await router.embed(
                        chunk,
                        model=embedding_model,
                        tenant_id=tenant_id,
                        db=db,
                        require_local=require_local,
                    ),
                    model=embedding_model,
                )
            )
        except EmbeddingUnavailable as exc:
            if require_embeddings:
                raise IngestionError(
                    f"no embedding for this document: {exc}", transient=True
                ) from exc
            unavailable = unavailable or str(exc)
            embeddings.append(None)
    if unavailable is not None:
        # Once per document, not per chunk. The chunks are still stored, so the
        # text is not lost; POST /knowledge/bases/{id}/reembed fills the
        # vectors in once the model is reachable.
        logger.warning(
            "embedding unavailable for kb %s model %s; %d of %d chunks of %s stored "
            "without a vector: %s",
            kb_id,
            embedding_model,
            sum(1 for e in embeddings if e is None),
            len(chunks),
            raw.source_uri,
            unavailable,
        )

    if chunks:
        # Only when this re-ingest actually produced something. A document that
        # extracted to nothing is not a newer version of anything, and
        # superseding on it would silently empty the base.
        await _supersede_previous_generation(
            db,
            tenant_id=tenant_id,
            data_source=data_source,
            kb_id=kb_id,
            source_uri=raw.source_uri,
        )

    if chunks:
        # The delivered list arrives with the generation it describes.
        await write_document_access(
            db,
            data_source=data_source,
            kb_id=kb_id,
            source_uri=raw.source_uri,
            access=raw.access,
        )
    else:
        # This version extracted to nothing, so the old generation stays live.
        # It must lose whoever the source dropped, but it may not gain whoever
        # the new version is shared with: that list describes other content.
        await _narrow_access(
            db,
            data_source=data_source,
            kb_id=kb_id,
            source_uri=raw.source_uri,
            access=raw.access,
        )

    for i, (chunk, embedding) in enumerate(zip(chunks, embeddings, strict=True)):
        db.add(
            m.KbChunk(
                tenant_id=tenant_id,
                data_source_id=data_source.id,
                kb_id=kb_id,
                content=chunk,
                embedding=embedding,
                source_uri=raw.source_uri,
                # The version each base holds, so a change stream can tell an
                # unchanged document per base rather than per source.
                chunk_metadata={"chunk_index": i, **metadata, "content_hash": raw.content_hash},
                classification=classification,
            )
        )
    await db.flush()
    return len(chunks)


async def _advance_cursor(
    db: AsyncSession,
    *,
    data_source: m.DataSource,
    hashes: list[str],
    uri_hashes: dict[str, str],
    sync_key: str | None = None,
    sync_value: dict[str, Any] | None = None,
) -> None:
    """Merge this sync's digests into the source cursor. Re-read, merge, reassign.

    The re-read replaces a blind overwrite from an in-memory copy that may be
    minutes old by the time the fetch loop ends. Two things now write this
    column: this function, and the sweep, which removes a reduced document's
    digest so the document can come back if it is restored upstream (§5.6).
    Overwriting from stale memory would undo that eviction, and it was already a
    lost-update bug between two concurrent syncs of one source.

    `uri_hashes` is MERGED and never replaced: an incremental sync only ever sees
    the documents that changed, so replacing the map would drop every URI this
    sync did not touch and leave the eviction with nothing to subtract.
    """
    await db.refresh(data_source, ["cursor"])
    cursor: dict[str, Any] = dict(data_source.cursor or {})
    cursor["hashes"] = sorted(set(cursor.get("hashes") or []) | set(hashes))
    cursor["uri_hashes"] = {**(cursor.get("uri_hashes") or {}), **uri_hashes}
    if sync_key is not None:
        # One change-stream token per knowledge base: a source feeding two bases
        # is synced into each by its own job, and a shared token would hand the
        # second base only what changed after the first one's sync.
        tokens = dict(cursor.get("sync") or {})
        if sync_value is None:
            tokens.pop(sync_key, None)
        else:
            tokens[sync_key] = sync_value
        if tokens:
            cursor["sync"] = tokens
        else:
            cursor.pop("sync", None)
    # Bare JSONB with no MutableDict: an in-place mutation would silently not
    # persist, so every writer reassigns the whole dict.
    data_source.cursor = cursor


async def _held_versions(
    db: AsyncSession, *, tenant_id: uuid.UUID, data_source: m.DataSource, source_uri: str
) -> dict[uuid.UUID, set[str | None]]:
    """Per base where this source's copy of the document is live: the content
    hashes its live chunks were ingested from (`None` for chunks written before
    the hash was recorded, which never count as unchanged)."""
    rows = await db.execute(
        select(m.KbChunk.kb_id, m.KbChunk.chunk_metadata["content_hash"].astext)
        .where(
            m.KbChunk.tenant_id == tenant_id,
            m.KbChunk.data_source_id == data_source.id,
            m.KbChunk.source_uri == source_uri,
            m.KbChunk.deleted_at.is_(None),
        )
        .distinct()
    )
    held: dict[uuid.UUID, set[str | None]] = {}
    for base, digest in rows.all():
        held.setdefault(base, set()).add(digest)
    return held


async def _bases_holding(
    db: AsyncSession, *, tenant_id: uuid.UUID, data_source: m.DataSource, source_uri: str
) -> list[uuid.UUID]:
    """Every knowledge base where this source's copy of the document is live."""
    held = await _held_versions(
        db, tenant_id=tenant_id, data_source=data_source, source_uri=source_uri
    )
    return sorted(held)


async def _narrow_access(
    db: AsyncSession,
    *,
    data_source: m.DataSource,
    kb_id: uuid.UUID,
    source_uri: str,
    access: DocumentAccess | None,
) -> None:
    """Narrow a base's stored list to what the source now delivers, never widen.

    For a base whose live content is NOT the version this list came with: the
    new list may be wider because the new content is shared more widely, and
    granting that over the old content would show it to people the source never
    showed it to. So the stored list keeps only principals both lists name, and
    stays complete only if both are. No stored row -- nothing to narrow.
    """
    if not data_source.follow_source_access:
        return
    stored = await db.scalar(
        select(m.KbDocumentAccess).where(
            m.KbDocumentAccess.tenant_id == data_source.tenant_id,
            m.KbDocumentAccess.kb_id == kb_id,
            m.KbDocumentAccess.data_source_id == data_source.id,
            m.KbDocumentAccess.source_uri == source_uri,
        )
    )
    if stored is None:
        return
    delivered = access or DocumentAccess(principals=frozenset(), complete=False)
    await write_document_access(
        db,
        data_source=data_source,
        kb_id=kb_id,
        source_uri=source_uri,
        access=DocumentAccess(
            principals=frozenset(stored.principals) & delivered.principals,
            complete=bool(stored.complete) and delivered.complete,
        ),
    )


async def _apply_versioned_access(
    db: AsyncSession,
    *,
    data_source: m.DataSource,
    source_uri: str,
    access: DocumentAccess | None,
    content_hash: str | None,
    held: dict[uuid.UUID, set[str | None]],
    narrow_only: Collection[uuid.UUID] = (),
) -> bool:
    """Apply a list that belongs to one content version, to every base holding
    the document.

    Every base, not only the one being synced: a revoke left standing in a
    second base until that base's own sync is a revoke that did not happen. A
    base holding exactly `content_hash` gets the list in full -- it describes
    what that base serves. Every other base, and every base when the version is
    unknown (`None`), only narrows (`_narrow_access`): a wider list for another
    version would show old content to people the source never showed it to. A
    base without live chunks of the document gets no row. A base in
    `narrow_only` only narrows whatever it holds (a list written there after
    this one was read). Returns whether any base holds it.

    Bases are written in id order, as every writer of several bases' rows
    does: two syncs of one source into different bases each write the rows of
    both, and in opposite orders they could deadlock on them.
    """
    if not data_source.follow_source_access:
        return False
    for base, versions in sorted(held.items()):
        if content_hash is not None and versions == {content_hash} and base not in narrow_only:
            await write_document_access(
                db, data_source=data_source, kb_id=base, source_uri=source_uri, access=access
            )
        else:
            await _narrow_access(
                db, data_source=data_source, kb_id=base, source_uri=source_uri, access=access
            )
    return bool(held)


#: `IngestionJob.stats["kind"]` of a job that re-reads a source's access lists
#: (`run_access_sweep`). A content sync has no kind.
ACCESS_SWEEP_JOB = "access_sweep"

# The marker comment names the lock in a statement trace
# (tests/knowledge/test_lock_order.py); it is no lock of the audit chain.
_SOURCE_ACCESS_LOCK = "SELECT /* knowledge_source_access */ {fn}(hashtextextended(:key, 0))"


async def hold_source_access(
    db: AsyncSession, data_source_id: uuid.UUID, *, exclusive: bool
) -> None:
    """Hold the source's access lock until the transaction ends.

    A sync holds it shared for its whole transaction and the access sweep
    exclusively while it applies, so a sweep never writes an access row while a
    sync of the same source is in flight, nor the reverse. Without it a sweep's
    list read for the old version could land after a sync's new version was
    ingested with its own list, and overwrite it -- the upsert waits on the row
    and then writes over it. Syncs still run beside each other. Taken before
    any row lock, so it comes first in the order `tombstone.py` writes down.
    """
    fn = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    await db.execute(
        text(_SOURCE_ACCESS_LOCK.format(fn=fn)),
        {"key": f"knowledge-source-access:{data_source_id}"},
    )


async def _deletion_hold(
    db: AsyncSession, *, tenant_id: uuid.UUID, data_source: m.DataSource, uris: set[str]
) -> str | None:
    """Refuse a stream that would delete most of a base at once, in words.

    The stream's twin of reconcile's fraction refusal: a reset drive, a token
    from another drive and a connector bug all arrive as a flood of `deleted`
    changes, and the source's own word is not enough for that many. Measured
    per base this source feeds; one base over the limit holds every deletion.
    """
    if len(uris) <= _STREAM_DELETE_MIN_DOCUMENTS:
        return None
    rows = await db.execute(
        select(m.KbChunk.kb_id, m.KbChunk.source_uri)
        .where(
            m.KbChunk.tenant_id == tenant_id,
            m.KbChunk.data_source_id == data_source.id,
            m.KbChunk.deleted_at.is_(None),
        )
        .distinct()
    )
    live: dict[uuid.UUID, set[str]] = {}
    for base, uri in rows.all():
        live.setdefault(base, set()).add(uri)
    limit = get_settings().knowledge_vanish_ratio_limit
    for base, known in live.items():
        doomed = known & uris
        if len(doomed) > _STREAM_DELETE_MIN_DOCUMENTS and len(doomed) / len(known) > limit:
            return (
                f"the change stream deleted {len(doomed)} of {len(known)} document(s) of "
                f"knowledge base {base} in one pass, over the {limit:.0%} limit, so no "
                f"deletion was applied and the sync token was held. If the source really "
                f"lost them, use DELETE /knowledge/sources/{{id}}."
            )
    return None


async def _apply_deletion(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    data_source: m.DataSource,
    source_uri: str,
    now: datetime,
) -> bool:
    """Tombstone the document in every base that holds it, as an absence.

    `source_absent`, the reason an attested listing's absence ends in, so the
    grace window, restore and reduction treat it exactly like one. That path
    only takes chunks an observation marked, so the mark is written first, here,
    from the source's own word that the document is gone.
    """
    bases = await _bases_holding(
        db, tenant_id=tenant_id, data_source=data_source, source_uri=source_uri
    )
    if not bases:
        return False
    await db.execute(
        update(m.KbChunk)
        .where(
            m.KbChunk.tenant_id == tenant_id,
            m.KbChunk.data_source_id == data_source.id,
            m.KbChunk.source_uri == source_uri,
            m.KbChunk.deleted_at.is_(None),
            m.KbChunk.missing_since.is_(None),
        )
        .values(missing_since=now)
    )
    removed = False
    for base in bases:
        removal = await tombstone_document(
            db,
            tenant_id=tenant_id,
            kb_id=base,
            data_source_id=data_source.id,
            source_uri=source_uri,
            reason=SOURCE_ABSENT,
            reduce_now=False,
            now=now,
        )
        removed = removed or removal is not None
    return removed


def _access_gaps(connector: Connector | None, auth: AuthContext | None) -> dict[str, int]:
    """Documents this sync stored hidden, per reason, as the connector counts
    them with its optional `access_gaps(auth)` (`auth` names the run, since one
    connector serves every sync). Bounded like the skip reasons; anything it
    answers that is not a count is dropped, and its failure never fails a sync."""
    gaps = getattr(connector, "access_gaps", None)
    if not callable(gaps):
        return {}
    try:
        counts = gaps(auth)
        if not isinstance(counts, dict):
            return {}
        out: dict[str, int] = {}
        for reason, count in counts.items():
            if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
                continue
            key = str(reason)[:MAX_TEXT]
            if key not in out and len(out) >= MAX_REASONS:
                key = OTHER_REASON
            out[key] = out.get(key, 0) + count
        return out
    except Exception:
        logger.warning("access gaps of the sync could not be read", exc_info=True)
        return {}


def _stream_cursor(cursor: dict[str, Any] | None, sync_key: str) -> dict[str, Any]:
    """The source cursor as a change stream sees it: `"sync"` is the token stored
    for this base, or absent."""
    view = {k: v for k, v in (cursor or {}).items() if k != "sync"}
    token = ((cursor or {}).get("sync") or {}).get(sync_key)
    if token is not None:
        view["sync"] = token
    return view


async def run_source_sync(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    data_source: m.DataSource,
    kb_id: uuid.UUID,
    job: m.IngestionJob | None = None,
) -> m.IngestionJob:
    """Orchestrate a connector sync: loop the connector's fetch(), ingest each
    RawDocument, advance the source cursor, and record a single IngestionJob.

    When `job` is provided (the async worker passes the queued job it loaded),
    it is flipped to 'running' and reused; when None (direct/synchronous
    callers), a running job is created as before. Still flush-only, never
    commits -- the caller (endpoint or worker tenant_session) owns the commit.

    This is also the only code that knows whether a sync actually worked, which
    is why three things that look unrelated all live here: the write-path
    suppression that keeps an operator's erasure erased, the listing observation
    that stamps what a source no longer holds, and the rule that a connector-level
    failure advances nothing at all.

    A connector with `changes` (`ChangeStreamConnector`) is synced by its change
    stream instead of `fetch`: content changes ingest into this base up to the
    connector's `content_limit`, access changes and deletions apply to every base
    holding the document and are never limited, and the stream's token is kept
    for this base only after a complete pass. `ResyncRequired` falls back to the
    `fetch` path above, `attest_listing` included.

    The source's access lock is held shared for the whole sync
    (`hold_source_access`), so an access sweep of the source waits for it.
    """
    await hold_source_access(db, data_source.id, exclusive=False)
    # Read now: a bookkeeping savepoint rolled back below expires the row, and
    # reading it then would be lazy IO outside the async context.
    follows_access = bool(data_source.follow_source_access)
    if job is None:
        job = m.IngestionJob(
            tenant_id=tenant_id,
            data_source_id=data_source.id,
            kb_id=kb_id,
            status="running",
        )
        db.add(job)
        await db.flush()
    else:
        job.status = "running"
        await db.flush()

    kb = await db.get(m.KnowledgeBase, kb_id)
    if kb is not None and (kb.index_type or "internal") != "internal":
        job.status = "failed"
        job.stats = {
            **(job.stats or {}),
            "error": (
                "this knowledge base is connected to an external vector index — "
                "sync is not supported"
            ),
        }
        await db.flush()
        return job

    stats: dict[str, Any] = {
        "fetched": 0,
        "ingested": 0,
        "skipped": 0,
        "suppressed": 0,
        "chunks": 0,
        "access_missing": 0,
        "access_changed": 0,
        "deleted": 0,
        "deferred": 0,
        "unchanged": 0,
    }
    new_hashes: list[str] = []
    fetched_hashes: dict[str, str] = {}
    errors: list[str] = []
    fatal: str | None = None
    connector: Connector | None = None
    auth: AuthContext | None = None
    sync_report: SyncReport | None = None
    now = datetime.now(tz=UTC)
    # Change-stream state. `full_pass` is False only when a stream ran in place
    # of `fetch`; `sync_value` is the token to keep, set only after a stream
    # that ended normally and left no content change behind.
    sync_key = str(kb_id)
    full_pass = True
    resync = False
    sync_value: dict[str, Any] | None = None
    attest_stream = False

    try:
        connector = await resolve_connector(
            db, tenant_id=tenant_id, type_id=data_source.connector_type
        )
        # Always build a context: a connector may need a stored secret even
        # when the source has no OAuth connection (S3 keys, for instance).
        # token() is what refuses when there is no connected account.
        auth = SourceAuthContext(
            db, tenant_id=tenant_id, connection_id=data_source.oauth_connection_id
        )
        # Read once, before the first document. An erasure the next sync undoes
        # is not an erasure, and this is the only place that holds for a
        # connector which ignores the cursor entirely -- `upload.py` already
        # does, and any future etag/delta-token connector would too. A failure
        # here is deliberately fatal: ingesting without the suppression set would
        # walk an operator's deletion straight back in.
        suppressed = await suppressed_uris(
            db, tenant_id=tenant_id, kb_id=kb_id, data_source_id=data_source.id
        )
        with collect_sync_report() as sync_report:
            changes = getattr(connector, "changes", None)
            if callable(changes):
                full_pass = False
                limit_of = getattr(connector, "content_limit", None)
                limit = limit_of(data_source.config) if callable(limit_of) else None
                taken = 0
                token: SyncToken | None = None
                # Why the token cannot be kept, beyond "the stream did not end in
                # one": each makes the next stream re-deliver this window.
                hold_token = False
                stream_cursor = _stream_cursor(data_source.cursor, sync_key)
                tokenless = "sync" not in stream_cursor
                # Deletions wait for the end of the stream, so a flood of them
                # can be refused as a whole (`_deletion_hold`). A content change
                # after a deletion of the same URI is a re-creation and cancels it.
                pending_deletes: dict[str, None] = {}
                try:
                    async for item in changes(data_source.config, stream_cursor, auth):
                        if isinstance(item, SyncToken):
                            token = item
                            continue
                        # A change after the token means the token does not
                        # cover it: keep none rather than one that skips it.
                        token = None
                        if not isinstance(item, SourceChange):
                            errors.append(f"change stream yielded {type(item).__name__}")
                            hold_token = True
                            continue
                        if item.kind == "access":
                            # Access-only, but a base may hold another version
                            # than the one this list belongs to: only a base
                            # holding `item.content_hash` takes it in full.
                            if await _apply_versioned_access(
                                db,
                                data_source=data_source,
                                source_uri=item.source_uri,
                                access=item.access,
                                content_hash=item.content_hash,
                                held=await _held_versions(
                                    db,
                                    tenant_id=tenant_id,
                                    data_source=data_source,
                                    source_uri=item.source_uri,
                                ),
                            ):
                                stats["access_changed"] += 1
                            continue
                        if item.kind == "deleted":
                            pending_deletes[item.source_uri] = None
                            continue
                        raw = item.document
                        load = item.load if raw is None else None
                        if item.kind != "content" or (raw is None and load is None):
                            errors.append(f"unusable change {item.kind!r} for {item.source_uri}")
                            hold_token = True
                            continue
                        stats["fetched"] += 1
                        held = await _held_versions(
                            db,
                            tenant_id=tenant_id,
                            data_source=data_source,
                            source_uri=raw.source_uri if raw is not None else item.source_uri,
                        )
                        if load is not None:
                            # Decided before the document is read: an
                            # unchanged, suppressed or deferred version is
                            # never downloaded, nor its access read. Those
                            # old chunks keep their list until the access
                            # sweep reads it again (the stream may not carry
                            # sharing changes anyway).
                            if item.source_uri in suppressed:
                                stats["suppressed"] += 1
                                continue
                            if item.content_hash is not None and held.get(kb_id) == {
                                item.content_hash
                            }:
                                stats["unchanged"] += 1
                                pending_deletes.pop(item.source_uri, None)
                                continue
                            if limit is not None and taken >= limit:
                                stats["deferred"] += 1
                                continue
                            raw = await load()
                            if raw is not None and raw.source_uri != item.source_uri:
                                errors.append(
                                    f"change for {item.source_uri} loaded {raw.source_uri}"
                                )
                                hold_token = True
                                continue
                        if raw is None:
                            # `load` found nothing to ingest after all.
                            continue
                        # Before anything below can pass the content over --
                        # suppressed, unchanged, deferred, refused by ingest.
                        # The old chunks stay live in each of those cases and
                        # must not keep an audience the source has narrowed;
                        # nor may they gain one meant for the new content.
                        await _apply_versioned_access(
                            db,
                            data_source=data_source,
                            source_uri=raw.source_uri,
                            access=raw.access,
                            content_hash=raw.content_hash,
                            held=held,
                        )
                        if raw.source_uri in suppressed:
                            stats["suppressed"] += 1
                            continue
                        if held.get(kb_id) == {raw.content_hash}:
                            # This base already holds this version: a stream
                            # re-delivering a window after a deferral must
                            # not spend the limit on it again, or it never
                            # advances.
                            stats["unchanged"] += 1
                            # Re-created as exactly what this base holds.
                            pending_deletes.pop(raw.source_uri, None)
                            continue
                        if limit is not None and taken >= limit:
                            # Past the limit the stream is still read to its
                            # end, so access changes and deletions behind it
                            # apply now.
                            stats["deferred"] += 1
                            continue
                        taken += 1
                        try:
                            n = await ingest_raw_document(
                                db,
                                tenant_id=tenant_id,
                                data_source=data_source,
                                kb_id=kb_id,
                                raw=raw,
                            )
                        except IngestionError as exc:
                            stats["skipped"] += 1
                            errors.append(str(exc))
                            # A permanent refusal counts as processed, or one
                            # bad file would hold the source for ever; a
                            # transient one comes again with the window.
                            hold_token = hold_token or exc.transient
                            continue
                        # Only a re-creation that landed cancels an earlier
                        # deletion of the URI. Suppressed or refused for good,
                        # the deletion stands; deferred or refused for now, the
                        # token is held and both come again. A version with no
                        # text wrote nothing and left the old generation live,
                        # so it has not landed either.
                        if n:
                            pending_deletes.pop(raw.source_uri, None)
                        stats["ingested"] += 1
                        stats["chunks"] += n
                        if data_source.follow_source_access and raw.access is None:
                            stats["access_missing"] += 1
                        new_hashes.append(raw.content_hash)
                        fetched_hashes[raw.source_uri] = raw.content_hash
                except ResyncRequired:
                    # What the stream said before this is still true and stays
                    # applied, deletions included.
                    resync = True
                # Any other failure has left this block: the job fails and the
                # token stays where it was, so the next stream says it again.
                if pending_deletes:
                    refused = await _deletion_hold(
                        db, tenant_id=tenant_id, data_source=data_source, uris=set(pending_deletes)
                    )
                    if refused is not None:
                        errors.append(refused)
                        stats["deletions_held"] = len(pending_deletes)
                        hold_token = True
                        logger.warning("knowledge: source %s -- %s", data_source.id, refused)
                    else:
                        for uri in pending_deletes:
                            if await _apply_deletion(
                                db,
                                tenant_id=tenant_id,
                                data_source=data_source,
                                source_uri=uri,
                                now=now,
                            ):
                                stats["deleted"] += 1
                if resync:
                    full_pass = True
                    stats["sync_token"] = "dropped"
                elif token is not None and stats["deferred"] == 0 and not hold_token:
                    sync_value = token.value
                    stats["sync_token"] = "kept"
                else:
                    # A deferred or transiently failed content change, an
                    # unusable item or a refused deletion flood must come again,
                    # so the token is not kept and the next stream starts where
                    # this one did.
                    stats["sync_token"] = "held"
                # A stream with no token to start from enumerated everything, so
                # it attests a listing like a full pass does.
                attest_stream = not resync and tokenless
            if full_pass:
                async for raw in connector.fetch(data_source.config, data_source.cursor, auth):
                    stats["fetched"] += 1
                    if raw.source_uri in suppressed:
                        stats["suppressed"] += 1
                        continue
                    try:
                        n = await ingest_raw_document(
                            db, tenant_id=tenant_id, data_source=data_source, kb_id=kb_id, raw=raw
                        )
                    except IngestionError as exc:
                        stats["skipped"] += 1
                        errors.append(str(exc))
                        if not exc.transient:
                            # Refused for good, the old generation stays live:
                            # it must still lose whoever the source dropped,
                            # as the stream narrows before its ingest.
                            await _apply_versioned_access(
                                db,
                                data_source=data_source,
                                source_uri=raw.source_uri,
                                access=raw.access,
                                content_hash=raw.content_hash,
                                held=await _held_versions(
                                    db,
                                    tenant_id=tenant_id,
                                    data_source=data_source,
                                    source_uri=raw.source_uri,
                                ),
                            )
                        continue
                    stats["ingested"] += 1
                    stats["chunks"] += n
                    if data_source.follow_source_access and raw.access is None:
                        stats["access_missing"] += 1
                    new_hashes.append(raw.content_hash)
                    fetched_hashes[raw.source_uri] = raw.content_hash
    except Exception as exc:  # connector-level failure must not strand the job as "running"
        fatal = str(exc)
        if "sync_token" in stats or not full_pass:
            # A failed sync advances nothing, the stored token included.
            stats["sync_token"] = "held"

    # Everything from here down is BOOKKEEPING -- the cursor, the counters, the
    # listing observation -- and each half runs inside a SAVEPOINT of its own.
    #
    # Not defensive plumbing: measured. A deadlock on `data_source`/
    # `knowledge_base` (the lock order this slice now fixes, but any lock this
    # code takes can lose a race) aborts the whole transaction, and this block
    # sits OUTSIDE the try above, so the exception escaped `run_source_sync`,
    # the worker's `tenant_session` rolled back, and every document the sync had
    # already ingested and flushed was lost with the job left un-transitioned --
    # a wholly disproportionate price for failing to update a counter. Inside a
    # savepoint, the same abort rolls back to the savepoint and the documents,
    # which were flushed before it opened, survive to be committed. The job says
    # what did not get written.
    bookkeeping_error: str | None = None

    if fatal is None:
        # Amendment A2: a failed sync advances NOTHING. This bookkeeping used to
        # sit outside the try, so an expired token moved the cursor exactly as if
        # the sync had succeeded and every document the connector never reached
        # was then skipped by its own hash cursor for ever after. The job records
        # "failed" with its error -- that is the record of what happened -- and
        # the counters are recovered by the next successful sync, which counts
        # rows rather than trusting a counter.
        try:
            async with db.begin_nested():
                await _advance_cursor(
                    db,
                    data_source=data_source,
                    hashes=new_hashes,
                    uri_hashes=fetched_hashes,
                    # Stored after a complete stream, dropped after a resync,
                    # left alone otherwise (no stream, or a deferred change).
                    sync_key=sync_key if sync_value is not None or resync else None,
                    sync_value=sync_value,
                )
                data_source.last_sync_at = now.isoformat()
                # This source and no other. Recomputing every source feeding the
                # base took a row lock on each of them right after
                # `_advance_cursor` had locked this one, which is an AB/BA
                # deadlock between two concurrent syncs into one base.
                await recompute_freshness(
                    db, tenant_id=tenant_id, kb_id=kb_id, source_ids={data_source.id}
                )
        except Exception as exc:
            bookkeeping_error = f"bookkeeping failed: {exc}"
        else:
            # `recompute_freshness` writes `doc_count` with a set-based UPDATE,
            # so without this the object the caller is holding would keep
            # reporting the count from before this sync.
            await db.refresh(data_source, ["doc_count"])

    if fatal is None and connector is not None:
        # An admin narrowed this source's selection (`cursor["scope_changed"]`).
        # Pruned here, after the fetch loop -- the prune is core's, not the
        # connector's -- with this sync's own collector re-installed so the
        # `scope_emptied` note lands on this job's notes; and BEFORE the
        # listing observation below: a pruned document is no longer live, so
        # reconcile neither counts it toward its vanish ratio (which would hold
        # the source over the admin's own edit) nor marks it missing.
        # Only after a sync with no connector-level failure; the flag survives
        # anything short of a pruning savepoint that completed.
        try:
            with resume_sync_report(sync_report):
                async with db.begin_nested():
                    pruned = await apply_scope_change(
                        db,
                        tenant_id=tenant_id,
                        data_source=data_source,
                        connector=connector,
                        auth=auth,
                        now=now,
                    )
        except Exception as exc:
            bookkeeping_error = bookkeeping_error or f"scope prune failed: {exc}"
        else:
            if pruned is not None:
                stats["scope_pruned"] = pruned

    if connector is not None and fatal is None and not full_pass and not attest_stream:
        # A stream from a stored token is not a listing. Its deletions arrived as
        # changes, and a full listing on every short-interval sync is the cost
        # the stream exists to avoid. `attest_listing` runs after a stream that
        # started without a token (it enumerated everything, spec §4) and with
        # the full pass after a resync.
        stats["reconcile"] = "change_stream"
    elif connector is not None:
        # AFTER the cursor write-back, where §4.1 put it before it. The
        # observation can refuse a listing, and a refusal appends
        # `knowledge.reconcile_held`, which takes the tenant's audit advisory
        # lock -- so run first it made a held sync acquire that lock and THEN
        # write `knowledge_base` in the freshness recount, while every operator
        # path writes `knowledge_base` and then appends. That is the module lock
        # order of `tombstone.py` backwards, and it deadlocked. Nothing in the
        # observation reads the cursor or the counters, so moving it costs
        # nothing. It still stamps facts on rows and never deletes, and it is
        # still handed the CONNECTOR-level fatal rather than the job status: one
        # unsupported content type makes a job "partial" and says nothing at all
        # about whether the listing was complete.
        try:
            async with db.begin_nested():
                stats["reconcile"] = await observe_listing(
                    db,
                    tenant_id=tenant_id,
                    data_source=data_source,
                    kb_id=kb_id,
                    connector=connector,
                    auth=auth,
                    fatal=fatal,
                    now=now,
                )
        except Exception as exc:
            # `observe_listing` already swallows everything the CONNECTOR can do
            # to it; what is left is the database refusing the transaction, and
            # a mark that was not written costs nothing but a later sync.
            stats["reconcile"] = "error"
            bookkeeping_error = bookkeeping_error or f"reconciliation failed: {exc}"

    if bookkeeping_error is not None:
        # Recorded as an error rather than swallowed: the documents are kept, and
        # the job is the honest record that the cursor or the counters did not
        # move. The status ladder below then reads "partial" -- work landed,
        # something did not.
        errors.append(bookkeeping_error)

    if fatal is not None:
        stats["error"] = fatal
        job.status = "failed"
    elif errors and stats["ingested"] == 0:
        job.status = "failed"
    elif errors:
        job.status = "partial"
    else:
        job.status = "succeeded"
    if errors:
        stats["errors"] = errors
    # What the connector left out, and why. Read from the collector this sync
    # installed (never from the connector, which is shared by every sync), and
    # only when there is something to say.
    if sync_report is not None:
        if sync_report.skipped:
            stats["skipped_by_reason"] = dict(sync_report.skipped)
        if sync_report.notes:
            stats["notes"] = list(sync_report.notes)
    gaps = _access_gaps(connector, auth) if follows_access else {}
    if gaps:
        stats["access_gaps"] = gaps
    job.stats = dict(stats)
    # Stamped on the SOURCE, not just the job: `connected` is transport
    # reachability and does not move on a sync failure, so without this the
    # only place a failed sync was ever visible was a job row the UI had to
    # already be polling -- gone the moment the toast that read it scrolled
    # away. "partial" counts as failed here too: something in it errored, and
    # that error is exactly what a user re-opening this source needs to see.
    if job.status == "succeeded":
        data_source.last_sync_status = "ok"
        data_source.last_sync_error = None
    else:
        data_source.last_sync_status = "failed"
        data_source.last_sync_error = fatal or "; ".join(errors) or "sync failed"
    record_ingestion_job(job.status)
    await db.flush()
    return job


@dataclass
class SweepReport:
    """What one access sweep did. `widened` and `narrowed` count stored lists
    (one per base and document) that gained or lost a principal or their
    completeness; `swept` counts documents read with a list, `hidden_missing`
    documents the connector did not answer for."""

    swept: int = 0
    widened: int = 0
    narrowed: int = 0
    hidden_missing: int = 0
    errors: int = 0
    error: str | None = None
    #: The connector's own count of documents it read without a usable list,
    #: per reason, like a content sync's `stats["access_gaps"]`.
    access_gaps: dict[str, int] = field(default_factory=dict)

    def stats(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "swept": self.swept,
            "widened": self.widened,
            "narrowed": self.narrowed,
            "hidden_missing": self.hidden_missing,
            "errors": self.errors,
        }
        if self.access_gaps:
            out["access_gaps"] = dict(self.access_gaps)
        if self.error is not None:
            out["error"] = self.error
        return out


#: Subtracted from the database clock when a sweep starts. Stored lists are
#: stamped with the same clock at write time (`write_document_access`), so no
#: skew needs covering; a second absorbs statement timing at the boundary.
#: Too large only defers a widening to the next sweep.
_SWEEP_CLOCK_MARGIN = timedelta(seconds=1)


@dataclass
class AccessRead:
    """What the read phase of a sweep learned, before anything is applied.

    `started` is when it began, from the database clock less a second: a stored
    list written at or after it (stamped with the same clock) may be newer than
    what the connector read, and only narrows. `answered` maps each URI the
    connector answered for to its list and content version; `error` is set
    when the connector failed."""

    started: datetime
    uris: list[str]
    answered: dict[str, tuple[DocumentAccess | None, str | None]] = field(default_factory=dict)
    error: str | None = None
    #: Documents the connector read without a usable list, per reason
    #: (`_access_gaps`), as far as it got.
    gaps: dict[str, int] = field(default_factory=dict)


async def _stored_lists(
    db: AsyncSession, *, data_source: m.DataSource, source_uri: str
) -> dict[uuid.UUID, tuple[frozenset[str], bool, datetime]]:
    rows = await db.execute(
        select(
            m.KbDocumentAccess.kb_id,
            m.KbDocumentAccess.principals,
            m.KbDocumentAccess.complete,
            m.KbDocumentAccess.updated_at,
        )
        .where(
            m.KbDocumentAccess.tenant_id == data_source.tenant_id,
            m.KbDocumentAccess.data_source_id == data_source.id,
            m.KbDocumentAccess.source_uri == source_uri,
        )
        .execution_options(populate_existing=True)
    )
    return {
        base: (frozenset(who), bool(complete), stamped)
        for base, who, complete, stamped in rows.all()
    }


async def _sweep_one(
    db: AsyncSession,
    *,
    data_source: m.DataSource,
    source_uri: str,
    access: DocumentAccess | None,
    content_hash: str | None,
    started: datetime,
    report: SweepReport,
) -> bool:
    """Apply one swept list to every base holding the document, counting what
    changed. A base whose stored list was written since the sweep started only
    narrows: that list may be newer than the one read. Returns whether any base
    holds the document."""
    held = await _held_versions(
        db, tenant_id=data_source.tenant_id, data_source=data_source, source_uri=source_uri
    )
    if not held:
        return False
    before = await _stored_lists(db, data_source=data_source, source_uri=source_uri)
    await _apply_versioned_access(
        db,
        data_source=data_source,
        source_uri=source_uri,
        access=access,
        content_hash=content_hash,
        held=held,
        narrow_only={base for base, (_, _, stamped) in before.items() if stamped >= started},
    )
    after = await _stored_lists(db, data_source=data_source, source_uri=source_uri)
    for base, (who, complete, _) in after.items():
        was, was_complete, _ = before.get(base, (frozenset(), False, started))
        if who - was or (complete and not was_complete):
            report.widened += 1
        if was - who or (was_complete and not complete):
            report.narrowed += 1
    return True


async def read_source_access(tenant_id: uuid.UUID, data_source_id: uuid.UUID) -> AccessRead:
    """The read phase of an access sweep, in a transaction of its own.

    It ends before the apply phase takes the source's access lock, so nothing
    it locked -- a token refresh locks its `oauth_connection` row -- is held
    while that lock is waited for, and no transaction stays open for the
    connector's network reads beyond this one, which takes no lock of the
    knowledge tables."""
    async with tenant_session(tenant_id) as db:
        clock = await db.scalar(select(func.clock_timestamp()))
        read = AccessRead(started=clock - _SWEEP_CLOCK_MARGIN, uris=[])
        ds = await db.get(m.DataSource, data_source_id)
        if ds is None or ds.deleted_at is not None or not ds.follow_source_access:
            return read
        read.uris = await live_source_uris(db, tenant_id=tenant_id, data_source_id=ds.id)
        wanted = set(read.uris)
        try:
            connector = await resolve_connector(db, tenant_id=tenant_id, type_id=ds.connector_type)
            sweep = getattr(connector, "sweep_access", None)
            if not callable(sweep):
                raise ConnectorError("this source's connector cannot read access lists again")
            if read.uris:
                auth = SourceAuthContext(
                    db, tenant_id=tenant_id, connection_id=ds.oauth_connection_id
                )
                try:
                    async for uri, access, content_hash in sweep(ds.config, auth, list(read.uris)):
                        if uri in wanted:
                            read.answered[uri] = (access, content_hash)
                finally:
                    read.gaps = _access_gaps(connector, auth)
        except Exception as exc:
            read.error = str(exc) or type(exc).__name__
            logger.warning("knowledge: access sweep of source %s failed: %s", ds.id, exc)
    return read


async def apply_access_sweep(
    db: AsyncSession, data_source: m.DataSource, read: AccessRead
) -> SweepReport:
    """The apply phase: every list read, then every URI left unanswered hidden
    (only after a read that did not fail). Under the source's exclusive access
    lock (`hold_source_access`), so it waits for any sync of the source in
    flight and measures against what that sync committed. Flush-only."""
    report = SweepReport(access_gaps=dict(read.gaps))
    if read.error is not None:
        report.errors += 1
        report.error = read.error
    if not data_source.follow_source_access:
        return report
    await hold_source_access(db, data_source.id, exclusive=True)
    for uri, (access, content_hash) in read.answered.items():
        if await _sweep_one(
            db,
            data_source=data_source,
            source_uri=uri,
            access=access,
            content_hash=content_hash,
            started=read.started,
            report=report,
        ):
            report.swept += 1
    if read.error is None:
        for uri in read.uris:
            if uri in read.answered:
                continue
            # Narrowed to nothing, so it cannot widen anything either.
            if await _sweep_one(
                db,
                data_source=data_source,
                source_uri=uri,
                access=None,
                content_hash=None,
                started=read.started,
                report=report,
            ):
                report.hidden_missing += 1
    await db.flush()
    return report


async def run_access_sweep(db: AsyncSession, data_source: m.DataSource) -> SweepReport:
    """Read every live document's access list of the source again and apply it.

    The source's change stream may not carry sharing changes; then this is the
    only path a revoke takes to people without a live check. The URIs are those
    of the source's live chunks in every base, so a document without a stored
    list gets one. The connector's `sweep_access` (`AccessSweepingConnector`)
    answers each with the list and the content version it was read against, and
    each is applied like a streamed access change (`_apply_versioned_access`):
    in full only where a base holds exactly that version and its stored list
    was not written since the sweep started, else narrowing. A URI it does not
    answer for is hidden in every base, never deleted.

    Two phases: `read_source_access` in a transaction of its own that has ended
    before `apply_access_sweep` takes the source lock in `db`. `db` must hold
    no lock when this is called (the worker calls the two phases itself, in
    fresh sessions). A connector failure fails the sweep: what was read before
    it is still applied (true facts), and nothing is hidden.
    """
    read = await read_source_access(data_source.tenant_id, data_source.id)
    return await apply_access_sweep(db, data_source, read)


def check_embedding_fits(embedding: list[float] | None, *, model: str) -> list[float] | None:
    """Refuse an embedding the column cannot hold, in words.

    A dimension mismatch otherwise surfaces as a raw driver error inside a 500 --
    `expected 1536 dimensions, not 768` -- which names neither the model that
    produced it nor the setting to change. Live, 2026-07-28, that mismatch made
    the knowledge base unusable out of the box and took a database log to
    diagnose.
    """
    if embedding is None:
        return None
    if not embedding:
        # No vector at all is a refusal of this input, not a deployment whose
        # model is the wrong size; delivering it again changes nothing.
        raise IngestionError(f"the embedding model {model!r} returned an empty vector")
    if len(embedding) != EMBED_DIM:
        raise IngestionError(
            f"the embedding model {model!r} produces {len(embedding)}-dimension "
            f"vectors, but this deployment stores {EMBED_DIM}. Point "
            "OC8_DEFAULT_EMBEDDING_MODEL at a model of the right size, or change "
            "EMBED_DIM and re-embed everything already stored.",
            transient=True,
        )
    return embedding


async def ingest_document(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb_id: uuid.UUID,
    filename: str,
    content: str,
    content_type: str,
) -> m.IngestionJob:
    """Upload-path wrapper: build a RawDocument for the uploaded file and drive
    it through the shared ingestion tail, preserving the original job/freshness
    bookkeeping and error semantics."""
    kb = await db.get(m.KnowledgeBase, kb_id)
    if kb is None or kb.deleted_at is not None:
        # A deleted base and a base that never existed answer identically, and
        # both refuse. Measured before this line: DELETE the base, then upload
        # into it -> 200, and the document was retrievable by every granted agent
        # while the operator could not list it, could not delete it and could not
        # see the base at all. The only removal path left was raw SQL against
        # `kb_chunk` -- the thing this slice exists to end.
        raise KnowledgeBaseNotFoundError("knowledge base not found")
    if (kb.index_type or "internal") != "internal":
        raise IngestionError(
            "this knowledge base is connected to an external vector index — "
            "ingest and sync are not supported; search the remote collection instead"
        )

    data_source = m.DataSource(
        tenant_id=tenant_id, connector_type="upload", name=filename, connected=True
    )
    db.add(data_source)
    await db.flush()
    job = m.IngestionJob(
        tenant_id=tenant_id,
        data_source_id=data_source.id,
        kb_id=kb_id,
        status="running",
        trigger=JOB_TRIGGER_MANUAL,  # a person uploaded the document
    )
    db.add(job)
    await db.flush()

    try:
        extracted = extract_text(content=content, content_type=content_type)
    except IngestionError as exc:
        job.status = "failed"
        job.stats = {"error": str(exc)}
        data_source.last_sync_status = "failed"
        data_source.last_sync_error = str(exc)
        record_ingestion_job(job.status)
        await db.flush()
        raise

    if len(extracted) > MAX_DOCUMENT_LENGTH:
        error = f"document exceeds {MAX_DOCUMENT_LENGTH} characters"
        job.status = "failed"
        job.stats = {"error": error}
        data_source.last_sync_status = "failed"
        data_source.last_sync_error = error
        record_ingestion_job(job.status)
        await db.flush()
        raise IngestionError(error)

    raw = RawDocument(
        source_uri=f"upload://{data_source.id}/{filename}",
        title=filename,
        content=content,
        content_type=content_type,
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
        metadata={"filename": filename},
    )
    n = await ingest_raw_document(
        db, tenant_id=tenant_id, data_source=data_source, kb_id=kb_id, raw=raw
    )

    fresh: dict[str, Any] = dict(kb.freshness or {})
    fresh["docs"] = int(fresh.get("docs", 0)) + 1
    fresh["chunks"] = int(fresh.get("chunks", 0)) + n
    fresh["updated"] = datetime.now(tz=UTC).isoformat()
    kb.freshness = fresh

    data_source.doc_count = 1
    data_source.last_sync_at = datetime.now(tz=UTC).isoformat()
    data_source.last_sync_status = "ok"
    data_source.last_sync_error = None

    job.status = "succeeded"
    job.stats = {"chunks": n, "chars": len(extracted)}
    record_ingestion_job(job.status)
    await db.flush()
    return job


async def reembed_knowledge_base(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb: m.KnowledgeBase,
    limit: int | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    """Embed this base's live chunks that have no vector, with its current
    `embedding_model`. Idempotent: a chunk that already has a vector is never
    touched, so calling it again only does what is still missing.

    `reset=True` first clears every live vector of the base -- what a change
    of `embedding_model` needs, because vectors from two models in one base
    are not comparable. A cleared chunk is simply "missing" until it is
    embedded again, never wrongly ranked.

    Stops at the first chunk the model cannot embed: if the provider is down,
    every further call would fail the same way. Flush-only, like the rest of
    this module; the caller owns the commit. Returns
    `{"embedded", "remaining", "error"}`.
    """
    scope = (
        m.KbChunk.tenant_id == tenant_id,
        m.KbChunk.kb_id == kb.id,
        m.KbChunk.deleted_at.is_(None),
    )
    if reset:
        await db.execute(update(m.KbChunk).where(*scope).values(embedding=None))
    stmt = (
        live_chunks()
        .where(m.KbChunk.tenant_id == tenant_id, m.KbChunk.kb_id == kb.id)
        .where(m.KbChunk.embedding.is_(None))
        .order_by(m.KbChunk.id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    router = get_model_router()
    pending = list((await db.execute(stmt)).scalars().all())
    source_ids = {c.data_source_id for c in pending if c.data_source_id is not None}
    source_labels: dict[uuid.UUID, str] = {}
    if source_ids:
        rows = await db.execute(
            select(m.DataSource.id, m.DataSource.classification).where(
                m.DataSource.tenant_id == tenant_id, m.DataSource.id.in_(source_ids)
            )
        )
        source_labels = {sid: label for sid, label in rows.all()}
    embedded = 0
    error: str | None = None
    for chunk in pending:
        require_local = require_local_reason(
            kb=kb,
            classification=strictest(
                chunk.classification,
                source_labels.get(chunk.data_source_id) if chunk.data_source_id else None,
            ),
        )
        try:
            chunk.embedding = check_embedding_fits(
                await router.embed(
                    chunk.content,
                    model=kb.embedding_model,
                    tenant_id=tenant_id,
                    db=db,
                    require_local=require_local,
                ),
                model=kb.embedding_model,
            )
        except (EmbeddingUnavailable, IngestionError) as exc:
            error = str(exc)
            logger.warning(
                "re-embed of kb %s with model %s stopped: %s", kb.id, kb.embedding_model, exc
            )
            break
        embedded += 1
    await db.flush()
    remaining = await db.scalar(
        select(func.count()).select_from(m.KbChunk).where(*scope, m.KbChunk.embedding.is_(None))
    )
    return {"embedded": embedded, "remaining": int(remaining or 0), "error": error}
