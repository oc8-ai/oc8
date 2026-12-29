"""Knowledge platform, memory, and MCP connections (tech-spec §6.2, §10, §11)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
    Computed,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, validates

from oc8.db.base import Base, TimestampMixin
from oc8.models._mixins import PkMixin, SoftDeleteMixin, TenantMixin

#: Must match what `Settings.default_embedding_model` actually produces. It said
#: 1536 (OpenAI's size) while the default model has long been nomic-embed-text,
#: which produces 768 -- so every ingest died with `expected 1536 dimensions, not
#: 768` and the knowledge base was unusable out of the box. Changing the
#: embedding model means changing this AND re-embedding everything stored.
EMBED_DIM = 768

#: `KnowledgeBase.kind`: a base the organisation manages and grants ...
KB_KIND_SHARED = "shared"
#: ... or the hidden base of ONE chat session, holding its large files (spec
#: §5.4). Never listed, picked, granted or searched like a shared base; only
#: the chat it belongs to reaches it (`oc8.chat.files_kb`).
KB_KIND_CHAT = "chat"
#: `DataSource.connector_type` of the one source that feeds a chat's base. Not
#: a connector anyone can sync, and hidden wherever data sources are listed.
CHAT_UPLOAD_CONNECTOR = "chat_upload"


class DataSource(Base, PkMixin, TenantMixin, TimestampMixin, SoftDeleteMixin):
    """A deleted source is retired, not vaporised: its IngestionJob rows and the
    tombstones of everything it ever ingested still point at it."""

    __tablename__ = "data_source"

    connector_type: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    cursor: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    oauth_connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    classification: Mapped[str] = mapped_column(Text, nullable=False, default="internal")
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    schedule_cron: Mapped[str | None] = mapped_column(Text)
    connected: Mapped[bool] = mapped_column(nullable=False, default=False)
    #: Text holding an isoformat string, for historical reasons. Use
    #: `last_attested_sync_at` as the model for any new timestamp here.
    last_sync_at: Mapped[str | None] = mapped_column(Text)
    doc_count: Mapped[int] = mapped_column(nullable=False, default=0)
    #: Stamped ONLY by a sync that carried an attestation and hit no
    #: connector-level fatal. A real timestamptz, not Text like `last_sync_at`,
    #: because its whole job is the comparison against `KbChunk.missing_since`.
    last_attested_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: 'held' = core refused an attested listing as implausible and is doing
    #: nothing to this source until a human looks. A state column, like
    #: `agent_run.evidence_state`, so the situation is not re-derived every tick.
    reconcile_state: Mapped[str] = mapped_column(
        Text, nullable=False, default="ok", server_default="ok"
    )
    #: Why it is held, in words. A hold with no reason sends an operator hunting
    #: a bug in the sweep.
    reconcile_note: Mapped[str | None] = mapped_column(Text)
    #: Set at the end of the last completed sync (`run_source_sync`'s single
    #: funnel). null = never synced yet. Deliberately separate from
    #: `connected` (transport/credentials reachable), which a failed sync does
    #: NOT move -- without this a red sync failure was invisible behind an
    #: unrelated green "connected" dot.
    last_sync_status: Mapped[str | None] = mapped_column(Text)
    #: Human-readable reason for the last "failed" sync. null once
    #: `last_sync_status` is "ok" again, or before the first sync ever ran.
    last_sync_error: Mapped[str | None] = mapped_column(Text)
    #: Opt-in: when true, retrieval of this source's documents is limited to the
    #: people the source itself lets read them (`KbDocumentAccess`). Off by
    #: default, so existing sources keep their behaviour until an admin opts in.
    follow_source_access: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=text("false")
    )
    #: Whether a following source's organisation-wide documents reach everyone:
    #: off (the default), only a person whose own login at the source confirms
    #: them as a member of the organisation sees them -- not members without
    #: their own login, and not runs without a person. On, all of those do.
    org_wide_without_sign_in: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default=text("false")
    )
    #: When the access lists are refreshed on their own, apart from content syncs.
    access_schedule_cron: Mapped[str | None] = mapped_column(Text)
    #: When `schedule_cron` last fired (`knowledge.schedule`). null = never;
    #: the schedule then counts from the source's creation.
    last_scheduled_sync_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When the access schedule last fired, likewise.
    last_access_sweep_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "classification IN ('public','internal','confidential','restricted')",
            name="ck_source_classification",
        ),
        CheckConstraint(
            "reconcile_state = ANY (ARRAY['ok','held'])",
            name="ck_data_source_reconcile_state",
        ),
        CheckConstraint(
            "last_sync_status IS NULL OR last_sync_status = ANY (ARRAY['ok','failed'])",
            name="ck_data_source_last_sync_status",
        ),
    )


#: `IngestionJob.trigger`: what started a job, for the run log (migration
#: 0178). The source's schedule (`knowledge.schedule`, content sync or access
#: sweep) ...
JOB_TRIGGER_SCHEDULED = "scheduled"
#: ... a person (the sync route, a document upload) ...
JOB_TRIGGER_MANUAL = "manual"
#: ... or the source starting to follow access (`update_source`), which
#: queues a sweep and a content sync at once. NULL on a job from before 0178.
JOB_TRIGGER_ACCESS_SWEEP = "access_sweep"
JOB_TERMINAL_STATUSES = ("succeeded", "failed", "partial")


class IngestionJob(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "ingestion_job"

    data_source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    kb_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="queued")
    stats: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    #: One of the `JOB_TRIGGER_*` values; NULL on a job from before 0178.
    trigger: Mapped[str | None] = mapped_column(Text)
    #: When it went `running`, and when it reached a terminal status. Stamped
    #: by `_stamp_run_times` on every status change made through the ORM, so
    #: no path has to remember to; a stale queued job failed by a bulk UPDATE
    #: (`knowledge.schedule.fail_stale_job`) stamps `finished_at` itself.
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "status IN ('queued','running','succeeded','failed','partial')",
            name="ck_job_status",
        ),
        CheckConstraint(
            "trigger IN ('scheduled','manual','access_sweep')",
            name="ck_ingestion_job_trigger",
        ),
        # The run log of a source and of a base, newest first (0179).
        Index(
            "ix_ingestion_job_source_created",
            "tenant_id",
            "data_source_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        Index(
            "ix_ingestion_job_kb_created",
            "tenant_id",
            "kb_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    @validates("status")
    def _stamp_run_times(self, _key: str, status: str) -> str:
        """Only on a real change: the same status set again moves nothing.
        A job back on a non-terminal status has not finished any more."""
        if status == self.status:
            return status
        now = dt.datetime.now(tz=dt.UTC)
        if status in JOB_TERMINAL_STATUSES:
            self.finished_at = now
        else:
            self.finished_at = None
            if status == "running" and self.started_at is None:
                self.started_at = now
        return status


class KnowledgeBase(Base, PkMixin, TenantMixin, TimestampMixin, SoftDeleteMixin):
    __tablename__ = "knowledge_base"

    name: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    embedding_model: Mapped[str] = mapped_column(Text, nullable=False)
    chunking_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    classification: Mapped[str] = mapped_column(Text, nullable=False, default="internal")
    freshness: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    source_ids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="current")
    local_only: Mapped[bool] = mapped_column(nullable=False, default=False)
    #: ``internal`` (default) searches ``kb_chunk``. Any other value is a
    #: capa ``type_id`` resolved through ``resolve_vector_index`` — query-only,
    #: no ingest into oc8.
    index_type: Mapped[str] = mapped_column(Text, nullable=False, default="internal")
    #: Non-secret mapping for an external index (collection, table, field keys).
    #: Secrets live on ``credential_id``, never here.
    index_config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    #: Required when ``index_type`` is not ``internal``. Points at a
    #: ``Credential`` whose type matches the capa's ``credential_type``.
    credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    #: `KB_KIND_SHARED` or `KB_KIND_CHAT` (migration 0137).
    kind: Mapped[str] = mapped_column(
        Text, nullable=False, default=KB_KIND_SHARED, server_default=KB_KIND_SHARED
    )
    #: The chat session a `KB_KIND_CHAT` base belongs to; NULL for a shared one.
    chat_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)

    __table_args__ = (
        CheckConstraint("kind IN ('shared','chat')", name="ck_knowledge_base_kind"),
        # One live base per chat, so two uploads racing to create it end up
        # sharing one (`chat_kb_for` retries on the conflict).
        Index(
            "uq_knowledge_base_chat_session",
            "tenant_id",
            "chat_session_id",
            unique=True,
            postgresql_where=text("chat_session_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )


class KbDocumentAccess(Base, PkMixin, TenantMixin):
    """Who the source lets read one document: its access list, per document.

    Keyed like a document: (kb_id, data_source_id, source_uri). `principals` are
    opaque strings the connector produced; core only compares them. `complete`
    says the list is the whole truth -- a row that is not complete grants
    nothing, so an unreadable or partial list fails closed.
    """

    __tablename__ = "kb_document_access"

    kb_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    data_source_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    source_uri: Mapped[str] = mapped_column(Text, nullable=False)
    principals: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'")
    )
    complete: Mapped[bool] = mapped_column(nullable=False, default=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: dt.datetime.now(dt.UTC),
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "kb_id", "data_source_id", "source_uri", name="uq_kb_document_access_document"
        ),
        Index("ix_kb_document_access_principals", "principals", postgresql_using="gin"),
    )


class KbChunk(Base, PkMixin, TenantMixin, TimestampMixin, SoftDeleteMixin):
    """A tombstoned chunk is a record that a document was removed, not a document.

    Document identity is (tenant_id, data_source_id, kb_id, source_uri). `kb_id`
    belongs in it because a DataSource has no KB of its own -- the target base is
    a per-request parameter of the sync route -- so one source legitimately feeds
    several bases, and an identity that omitted it would delete out of all of
    them at once.
    """

    __tablename__ = "kb_chunk"

    kb_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBED_DIM))
    #: Full-text vector of `content` (migration 0143), computed by Postgres and
    #: never written: retrieval ranks by it next to `embedding`. Deferred, so
    #: loading a chunk does not carry it along.
    search_tsv: Mapped[str | None] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', coalesce(content, ''))", persisted=True),
        deferred=True,
    )
    source_uri: Mapped[str] = mapped_column(Text, nullable=False)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )
    classification: Mapped[str] = mapped_column(Text, nullable=False, default="internal")
    raw_object_key: Mapped[str | None] = mapped_column(Text)
    #: NULL means "written before 0045, provenance unknown", and such a row is
    #: never eligible for reconciliation -- unknown is not the same as absent.
    data_source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    #: 'operator_delete' | 'source_absent' | 'superseded' | 'scope_changed'. Not
    #: cosmetic: it decides reduction timing, write-path suppression and cursor
    #: eviction.
    deleted_reason: Mapped[str | None] = mapped_column(Text)
    #: When the content was actually destroyed. Split from `deleted_at` so that a
    #: deletion the system inferred stays recoverable for a grace window.
    reduced_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: When an attested listing FIRST omitted this document; cleared by any later
    #: authoritative listing containing it. A timestamp rather than a boolean so
    #: "a second attested sync a window later agreed" is one SQL comparison.
    missing_since: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "(deleted_at IS NULL AND deleted_reason IS NULL) OR "
            "(deleted_at IS NOT NULL AND deleted_reason = ANY "
            "(ARRAY['operator_delete','source_absent','superseded','scope_changed']))",
            name="ck_kb_chunk_deleted_reason",
        ),
        # A reduced row that still holds retrievable text is unrepresentable, so
        # "prove the document is gone" is a count(*) over content rather than an
        # audit of every path that might have forgotten to blank it.
        CheckConstraint(
            "reduced_at IS NULL OR (deleted_at IS NOT NULL AND content = '' AND embedding IS NULL)",
            name="ck_kb_chunk_reduced_is_empty",
        ),
        # Whether there is any passage with such a label (`chunks.passage_labelled`):
        # tombstones count, so nothing is said of them here (migration 0205).
        Index(
            "ix_kb_chunk_tenant_labelled",
            "tenant_id",
            "classification",
            postgresql_where=text("classification IN ('confidential', 'restricted')"),
        ),
    )


class KnowledgeGrant(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "knowledge_grant"

    kb_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    grantee_type: Mapped[str] = mapped_column(Text, nullable=False)
    grantee_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)

    __table_args__ = (
        CheckConstraint("grantee_type IN ('department','agent')", name="ck_grant_grantee"),
        UniqueConstraint("tenant_id", "kb_id", "grantee_type", "grantee_id", name="uq_grant"),
    )


class McpConnection(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "mcp_connection"

    department_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    server_url: Mapped[str] = mapped_column(Text, nullable=False)
    transport: Mapped[str] = mapped_column(Text, nullable=False, default="stdio")
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # Either a flat list of tool names, or -- what every plugin actually ships --
    # a right -> tools mapping ({"read": [...], "send": [...]}) that the frame
    # check needs to tell a lookup from a write. Both shapes are stored, and the
    # gateway branches on isinstance, so the declaration says both.
    scopes: Mapped[list[Any] | dict[str, Any]] = mapped_column(JSONB, nullable=False, default=list)
    # A Credential-backed login (agent tool login selection design). NULL for
    # every existing, department-scoped OAuth connection -- that flow (see
    # configure_plugin) is untouched and keeps using department_id instead.
    credential_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    health: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    connected: Mapped[bool] = mapped_column(nullable=False, default=False)


class MemoryStore(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "memory_store"

    tier: Mapped[str] = mapped_column(Text, nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    __table_args__ = (
        CheckConstraint("tier IN ('agent','department','company')", name="ck_memory_tier"),
        UniqueConstraint("tenant_id", "tier", "owner_id", name="uq_memory_store_tenant_tier_owner"),
    )


class MemoryRecord(Base, PkMixin, TenantMixin, TimestampMixin):
    __tablename__ = "memory_record"

    store_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, index=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBED_DIM))
    record_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict
    )
    written_by: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="approved")
    #: Who put the record there: an agent noting it with `memory_write`
    #: ("agent"), an agent drawing a lesson from an outcome ("learned"), or a
    #: person writing it by hand ("manual").
    origin: Mapped[str] = mapped_column(
        Text, nullable=False, default="agent", server_default="agent"
    )
    #: The run whose outcome a learned record came from, and why it was learned.
    source_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str | None] = mapped_column(Text)
    #: Marked whenever the record is recalled into a run.
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    #: Set when the record is retired: kept and shown, never recalled.
    archived_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    #: Of a member's note with Oscar: "always" stands whole in all their turns, "lookup" by
    #: its title only. Everybody else's records are "lookup", which changes nothing for them.
    kind: Mapped[str] = mapped_column(
        Text, nullable=False, default="lookup", server_default="lookup"
    )
    #: NULL: its first line (`memory.router.title_of`).
    title: Mapped[str | None] = mapped_column(Text)
    #: From then on no model is given it (`memory.router.unexpired`); the person still sees it.
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "kind = 'lookup' OR (kind = 'always' AND (metadata ->> 'member_id') IS NOT NULL)",
            name="ck_memory_record_kind",
        ),
        CheckConstraint(
            "status IN ('approved','pending','rejected')", name="ck_memory_record_status"
        ),
        CheckConstraint("origin IN ('agent','learned','manual')", name="ck_memory_record_origin"),
        # The nightly archive's scan (`oc8.learning.archive`): live lessons
        # by how long ago they were last recalled (migration 0172).
        Index(
            "ix_memory_record_learned_unused",
            "store_id",
            "last_used_at",
            postgresql_where=text("origin = 'learned' AND archived_at IS NULL"),
        ),
    )
