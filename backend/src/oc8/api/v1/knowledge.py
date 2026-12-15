"""Knowledge bases, data sources, and document ingestion (§11, minimal loop)."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import Field
from sqlalchemy import ColumnElement, and_, delete, or_, select

from oc8 import models as m
from oc8.api.deps import CurrentPrincipal, DbSession, require_departmental, require_permission
from oc8.api.v1._listquery import apply_group_order, apply_search, paginate
from oc8.api.v1._serializers import (
    browse_listing_to_dto,
    chunk_to_dto,
    datasource_to_dto,
    ingestion_job_to_dto,
    kb_to_dto,
    knowledge_document_to_dto,
    similar_chunk_to_dto,
    sync_run_to_dto,
)
from oc8.audit.chain import append_event
from oc8.auth.principal import Principal
from oc8.auth.totp_gate import member_id_for_principal
from oc8.authz.authority import authority_for_principal
from oc8.authz.permissions import AGENT, COPILOT_USE, KNOWLEDGE, MANAGE, VIEW, perm
from oc8.authz.scope import HumanActor
from oc8.caching.department_cache import purge_tenant
from oc8.capas.i18n import translations_for
from oc8.chat.reach import reachable_chat_agent
from oc8.config import get_settings
from oc8.knowledge.access import Viewer, live_check, source_access_hint
from oc8.knowledge.access_report import FinishedRun, access_reports, carries_access
from oc8.knowledge.browse import BrowseUnsupported, UnknownConnector, browse_draft
from oc8.knowledge.chunks import (
    bases_fed_by,
    linked_source_ids,
    list_chunks,
    list_documents,
    sources_feeding,
)
from oc8.knowledge.connectors.base import ConnectorError
from oc8.knowledge.connectors.context import SourceAuthContext
from oc8.knowledge.connectors.fetcher import safe_fetch
from oc8.knowledge.connectors.registry import (
    available_connectors,
    connector_catalogs,
    consent_pending_connectors,
    resolve_connector,
)
from oc8.knowledge.embedding_policy import require_local_reason
from oc8.knowledge.external_index import ExternalIndexRejected, validate_external_index_binding
from oc8.knowledge.ingest import (
    ACCESS_SWEEP_JOB,
    IngestionError,
    KnowledgeBaseNotFoundError,
    extract_text,
    ingest_document,
    reembed_knowledge_base,
)
from oc8.knowledge.retrieval import granted_kb_ids, similar_chunks, source_access_condition
from oc8.knowledge.schedule import NextRuns, content_sync_jobs, next_runs, valid_cron
from oc8.knowledge.scope_prune import FLAG as SCOPE_FLAG
from oc8.knowledge.scope_prune import picker_changes, record_scope_change, scope_flag
from oc8.knowledge.sources import SourceRejected, validate_source_config
from oc8.knowledge.tombstone import CATEGORY as AUDIT_CATEGORY
from oc8.knowledge.tombstone import (
    OPERATOR_DELETE,
    as_uuid,
    restore_document,
    tombstone_base,
    tombstone_document,
    tombstone_source,
    unlink_source_from_base,
)
from oc8.knowledge.vector_indexes.base import VectorIndexError
from oc8.knowledge.vector_indexes.registry import (
    INTERNAL_INDEX_TYPE,
    available_vector_indexes,
    resolve_vector_index,
)
from oc8.knowledge.worker import get_ingestion_queue
from oc8.modelrouter import EmbeddingUnavailable, get_model_router
from oc8.modelrouter.router import embedding_local_tag
from oc8.models.knowledge import (
    CHAT_UPLOAD_CONNECTOR,
    JOB_TRIGGER_ACCESS_SWEEP,
    JOB_TRIGGER_MANUAL,
    KB_KIND_SHARED,
)
from oc8.schemas.base import CamelModel
from oc8.schemas.dto import (
    BaseRemovalDTO,
    BrowseListingDTO,
    DataSourceDTO,
    DocumentRemovalDTO,
    DocumentRestoreDTO,
    GrantDTO,
    IngestionJobDTO,
    KbChunkPageDTO,
    KnowledgeBaseDTO,
    KnowledgeDocumentDTO,
    SimilarChunkDTO,
    SourceAccessHintDTO,
    SourceRemovalDTO,
    SourceUnlinkedFromBaseDTO,
    SyncRunPageDTO,
)
from oc8.schemas.paging import Page
from oc8.schemas.requests import (
    CreateGrantRequest,
    CreateKnowledgeBaseRequest,
    CreateSourceRequest,
    IngestDocumentRequest,
    SyncSourceRequest,
    UpdateKnowledgeBaseRequest,
    UpdateSourceRequest,
)
from oc8.tenants.activity import tenant_may_run
from oc8.triggers.zones import organisation_timezone

logger = logging.getLogger(__name__)

router = APIRouter()

# Writes are org_admin-only: a data source can carry an OAuth connection to a
# customer's cloud account, so an agent- or plugin-kind principal must not be
# able to create one or trigger a sync. Reads stay open -- agents retrieve.


class ConnectorCatalogDTO(CamelModel):
    """A tenant's usable source connectors and their declarative form schema."""

    type_id: str
    label: str | None = None
    description: str | None = None
    config_schema: dict[str, object]
    requires_oauth: str | None = None
    #: Whether a source can be set up with it now. A connector that signs in
    #: somewhere needs an active organisation connection of that provider:
    #: a source feeds shared knowledge, never one person's own account.
    usable: bool = True
    #: What is missing when it is not usable, e.g. "oauth:google", or
    #: "consent:knowledge:write" for a capa that defers that permission.
    missing: str | None = None
    #: The capa to grant the missing consent on (POST /capas/{id}/grant).
    capa_id: str | None = None
    #: `label`/`description` in every locale the contributing capa's
    #: `i18n/*.po` translates them into (capa-i18n design). Empty for a core
    #: connector; the frontend falls back to the English text.
    label_translations: dict[str, str] = {}
    description_translations: dict[str, str] = {}
    #: config property -> `title`/`description` -> {locale: text}.
    field_translations: dict[str, dict[str, dict[str, str]]] = {}
    #: The connector hands over who may read each document, so its sources
    #: can follow the source's own permissions (`followSourceAccess`).
    carries_access: bool = False
    #: It can read every held document's permissions again (an access sweep):
    #: turning `followSourceAccess` on then reads them right away.
    sweeps_access: bool = False


class VectorIndexCatalogDTO(CamelModel):
    """A tenant's usable query-only vector-index backends."""

    type_id: str
    label: str | None = None
    description: str | None = None
    config_schema: dict[str, object]
    credential_type: str


class BrowseDraftRequest(CamelModel):
    #: The draft source config, with the chosen credential. Never stored.
    config: dict[str, object] = {}
    path: str = Field("/", max_length=2048)


class PreviewIndexRequest(CamelModel):
    query: str = "test"
    limit: int = 5


@router.post(
    "/knowledge/connectors/{type_id}/browse",
    response_model=BrowseListingDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def browse_connector_draft(
    type_id: str, body: BrowseDraftRequest, db: DbSession, principal: CurrentPrincipal
) -> BrowseListingDTO:
    """List a folder of a connector from a draft config, so the source wizard
    can offer a picker before the source exists. Stores nothing."""
    try:
        listing = await browse_draft(
            db,
            tenant_id=principal.tenant_id,
            connector_type=type_id,
            config=dict(body.config),
            path=body.path,
        )
    except UnknownConnector as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown connector type") from exc
    except BrowseUnsupported as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This source can't be browsed.") from exc
    except ConnectorError as exc:
        # Already scrubbed by `browse_draft`: it names the failure, never the
        # connector's own words.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    catalogs = await connector_catalogs(db, tenant_id=principal.tenant_id)
    return browse_listing_to_dto(listing, catalogs.get(type_id))


def _translations(i18n: dict[str, dict[str, str]], text: object) -> dict[str, str]:
    return translations_for(i18n, text) if isinstance(text, str) and text else {}


def _field_translations(
    schema: object, i18n: dict[str, dict[str, str]]
) -> dict[str, dict[str, dict[str, str]]]:
    """Each config property's `title`/`description` in every translated
    locale, like `capas._resolve_setup_translations` does for a setup form."""
    if not i18n or not isinstance(schema, dict):
        return {}
    properties = schema.get("properties")
    out: dict[str, dict[str, dict[str, str]]] = {}
    for key, spec in (properties if isinstance(properties, dict) else {}).items():
        if not isinstance(spec, dict):
            continue
        for prop in ("title", "description"):
            resolved = _translations(i18n, spec.get(prop))
            if resolved:
                out.setdefault(str(key), {})[prop] = resolved
    return out


@router.get(
    "/knowledge/connectors",
    response_model=list[ConnectorCatalogDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_connectors(db: DbSession, principal: CurrentPrincipal) -> list[ConnectorCatalogDTO]:
    connectors = await available_connectors(db, tenant_id=principal.tenant_id)
    connected = set(
        (
            await db.execute(
                select(m.OAuthConnection.provider).where(
                    m.OAuthConnection.owner_member_id.is_(None),
                    m.OAuthConnection.status == "active",
                )
            )
        ).scalars()
    )
    # A capa that defers knowledge:write contributes nothing until it is
    # granted; its connectors are listed as waiting for that consent.
    pending = {
        type_id: entry
        for type_id, entry in (
            await consent_pending_connectors(db, tenant_id=principal.tenant_id)
        ).items()
        if type_id not in connectors
    }
    entries = {**connectors, **{t: connector for t, (connector, _, _) in pending.items()}}
    catalogs = await connector_catalogs(db, tenant_id=principal.tenant_id)
    out: list[ConnectorCatalogDTO] = []
    for type_id, connector in sorted(entries.items()):
        # Uploads are created by document upload, not as a configurable source.
        if type_id == "upload":
            continue
        provider = connector.requires_oauth
        missing = f"oauth:{provider}" if provider and provider not in connected else None
        capa_id: str | None = None
        if type_id in pending:
            _, pending_capa, permission = pending[type_id]
            missing, capa_id = f"consent:{permission}", str(pending_capa)
        i18n = catalogs.get(type_id, {})
        label = getattr(connector, "label", None)
        description = getattr(connector, "description", None)
        out.append(
            ConnectorCatalogDTO(
                type_id=type_id,
                label=label,
                description=description,
                label_translations=_translations(i18n, label),
                description_translations=_translations(i18n, description),
                field_translations=_field_translations(connector.config_schema, i18n),
                config_schema=connector.config_schema,
                requires_oauth=provider,
                usable=missing is None,
                missing=missing,
                capa_id=capa_id,
                carries_access=carries_access(connector),
                sweeps_access=callable(getattr(connector, "sweep_access", None)),
            )
        )
    return out


@router.get(
    "/knowledge/vector-indexes",
    response_model=list[VectorIndexCatalogDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_vector_indexes(
    db: DbSession, principal: CurrentPrincipal
) -> list[VectorIndexCatalogDTO]:
    indexes = await available_vector_indexes(db, tenant_id=principal.tenant_id)
    return [
        VectorIndexCatalogDTO(
            type_id=type_id,
            label=getattr(index, "label", None),
            description=getattr(index, "description", None),
            config_schema=index.config_schema,
            credential_type=index.credential_type,
        )
        for type_id, index in sorted(indexes.items())
    ]


#: Embedding models offered for a new base. Only models whose vectors are
#: EMBED_DIM wide belong here (see check_embedding_fits).
_LOCAL_EMBEDDING_MODELS = ("local/nomic-embed-text",)


class EmbeddingModelsDTO(CamelModel):
    default_model: str
    models: list[str]


@router.get(
    "/knowledge/embedding-models",
    response_model=EmbeddingModelsDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_embedding_models() -> EmbeddingModelsDTO:
    """The deployment's default embedding model (OC8_DEFAULT_EMBEDDING_MODEL)
    first, then the local ones. A bare tag is an Ollama model and is shown
    with the `local/` prefix the rest of the UI uses."""
    default = get_settings().default_embedding_model
    if "/" not in default:
        default = f"local/{default}"
    return EmbeddingModelsDTO(
        default_model=default,
        models=list(dict.fromkeys([default, *_LOCAL_EMBEDDING_MODELS])),
    )


def _embedding_model_for(requested: str | None, *, require_local: str | None) -> str:
    """The embedding model a base gets. With none requested, the deployment
    default -- unless the base's content must stay local and the default is a
    cloud model, in which case the local fallback. The default never loosens a
    base's own policy, and an explicit cloud model for such a base is refused
    rather than quietly swapped."""
    settings = get_settings()
    if requested is None:
        default = settings.default_embedding_model
        if require_local and embedding_local_tag(default) is None:
            return settings.local_embedding_model
        return default
    if require_local and embedding_local_tag(requested) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"embedding model {requested!r} is a cloud model, but this knowledge base's "
            f"content must stay local: {require_local}",
        )
    return requested


async def _live_base(db: DbSession, kb_id: uuid.UUID) -> m.KnowledgeBase:
    """The base, or a 404. A base another tenant owns is invisible under RLS and
    a deleted one is treated the same way: "no such base" and "you may not touch
    that base" must read identically, or the 404 confirms it exists.

    A chat's own base (spec §5.4) is not one of the organisation's bases: it
    answers like one that does not exist, on every route that names a base --
    read, edit, fill, sync into, grant or delete. Its chat deletes it."""
    kb = await db.get(m.KnowledgeBase, kb_id)
    if kb is None or kb.deleted_at is not None or kb.kind != KB_KIND_SHARED:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "knowledge base not found")
    return kb


async def _live_source(db: DbSession, source_id: uuid.UUID, tenant_id: uuid.UUID) -> m.DataSource:
    ds = await db.get(m.DataSource, source_id)
    if (
        ds is None
        or ds.tenant_id != tenant_id
        or ds.deleted_at is not None
        # The source feeding a chat's own base goes with that base.
        or ds.connector_type == CHAT_UPLOAD_CONNECTOR
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    return ds


async def _grants_for(db: DbSession) -> dict[uuid.UUID, tuple[list[str], list[str]]]:
    grants = (await db.execute(select(m.KnowledgeGrant))).scalars().all()
    out: dict[uuid.UUID, tuple[list[str], list[str]]] = {}
    for g in grants:
        depts, agents = out.setdefault(g.kb_id, ([], []))
        if g.grantee_type == "department":
            depts.append(str(g.grantee_id))
        else:
            agents.append(str(g.grantee_id))
    return out


async def _linked_sources_for(db: DbSession) -> dict[uuid.UUID, list[str]]:
    """Thin string-ifying wrapper: `api/v1/knowledge.py` is not on the
    `KbChunk` read-path allowlist (`tests/knowledge/test_read_path_guard.py`),
    so the actual query lives in `knowledge/chunks.py`."""
    return {
        kb_id: [str(source_id) for source_id in source_ids]
        for kb_id, source_ids in (await linked_source_ids(db)).items()
    }


@router.get(
    "/knowledge/bases",
    response_model=Page[KnowledgeBaseDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_bases(
    db: DbSession,
    search: str | None = None,
    group_by: str | None = None,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    # A deleted base is retired, not vaporised -- its tombstoned chunks still
    # point at it -- but it must not keep appearing in the product as
    # something an operator can still fill, unless asked for explicitly. Same
    # flag, same default and the same name as list_sources'.
    include_archived: bool = Query(False, alias="includeArchived"),
) -> Page[KnowledgeBaseDTO]:
    grants = await _grants_for(db)
    sources = await _linked_sources_for(db)
    # A chat's own base is never listed, archived or not (spec §5.4).
    stmt = select(m.KnowledgeBase).where(m.KnowledgeBase.kind == KB_KIND_SHARED)
    if not include_archived:
        stmt = stmt.where(m.KnowledgeBase.deleted_at.is_(None))
    stmt = apply_search(
        stmt,
        model=m.KnowledgeBase,
        columns=[m.KnowledgeBase.name, m.KnowledgeBase.description],
        search=search,
    )
    stmt = apply_group_order(
        stmt,
        model=m.KnowledgeBase,
        group_by=group_by,
        group_fields={"sensitivity": m.KnowledgeBase.classification},
        default_order=m.KnowledgeBase.created_at,
    )
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    return Page(
        items=[kb_to_dto(kb, *grants.get(kb.id, ([], [])), sources.get(kb.id, [])) for kb in rows],
        total_count=total,
    )


@router.get(
    "/knowledge/bases/{kb_id}",
    response_model=KnowledgeBaseDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def get_base(kb_id: uuid.UUID, db: DbSession) -> KnowledgeBaseDTO:
    kb = await _live_base(db, kb_id)
    grants = await _grants_for(db)
    sources = await _linked_sources_for(db)
    return kb_to_dto(kb, *grants.get(kb.id, ([], [])), sources.get(kb.id, []))


@router.post(
    "/knowledge/bases",
    response_model=KnowledgeBaseDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def create_base(
    body: CreateKnowledgeBaseRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> KnowledgeBaseDTO:
    index_type = (body.index_type or INTERNAL_INDEX_TYPE).strip() or INTERNAL_INDEX_TYPE
    index_config = dict(body.index_config or {})
    credential_id = body.credential_id

    if index_type == INTERNAL_INDEX_TYPE:
        credential_id = None
        index_config = {}
    else:
        try:
            await validate_external_index_binding(
                db,
                tenant_id=principal.tenant_id,
                index_type=index_type,
                index_config=index_config,
                credential_id=credential_id,
            )
        except ExternalIndexRejected as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    classification = body.classification or "internal"
    embedding_model = _embedding_model_for(
        body.embedding_model, require_local=require_local_reason(classification=classification)
    )

    kb = m.KnowledgeBase(
        tenant_id=principal.tenant_id,
        name=body.name,
        description=body.description,
        embedding_model=embedding_model,
        status="current",
        classification=classification,
        index_type=index_type,
        index_config=index_config,
        credential_id=credential_id,
    )
    db.add(kb)
    await db.flush()
    return kb_to_dto(kb, [], [])


@router.post(
    "/knowledge/bases/{kb_id}/preview-index",
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def preview_index(
    kb_id: uuid.UUID,
    body: PreviewIndexRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> dict[str, object]:
    """Probe-search an external index. Internal bases use the documents list."""
    kb = await _live_base(db, kb_id)
    if (kb.index_type or INTERNAL_INDEX_TYPE) == INTERNAL_INDEX_TYPE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "preview-index is only for external vector indexes",
        )
    if kb.credential_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "knowledge base has no credential")
    try:
        index = await resolve_vector_index(db, tenant_id=principal.tenant_id, type_id=kb.index_type)
        query_embedding = await get_model_router().embed(
            body.query,
            model=kb.embedding_model,
            tenant_id=principal.tenant_id,
            db=db,
            require_local=require_local_reason(kb=kb),
        )
        hits = await index.search(
            kb.index_config or {},
            SourceAuthContext(db, tenant_id=principal.tenant_id),
            credential_id=str(kb.credential_id),
            query_embedding=query_embedding,
            query_text=body.query,
            limit=max(1, min(body.limit, 20)),
        )
    except EmbeddingUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"embedding unavailable for model {kb.embedding_model!r}: {exc}",
        ) from exc
    except VectorIndexError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {
        "hits": [
            {
                "content": h.content,
                "sourceUri": h.source_uri,
                "score": h.score,
                "classification": h.classification,
            }
            for h in hits
        ]
    }


@router.patch(
    "/knowledge/bases/{kb_id}",
    response_model=KnowledgeBaseDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def update_base(
    kb_id: uuid.UUID, body: UpdateKnowledgeBaseRequest, db: DbSession, principal: CurrentPrincipal
) -> KnowledgeBaseDTO:
    """Edit a base's name, description, or embedding model. Not the DELETE
    below: that one is irreversible by design (§12.5.1). This is an ordinary
    metadata edit.

    Changing the embedding model of an internal base that already holds
    content clears every live vector (old and new models' vectors are not
    comparable) and re-embeds a first batch with the new model; the rest is
    filled by `POST /knowledge/bases/{id}/reembed`. An external index's
    vectors live outside oc8, so its model cannot change under content."""
    kb = await _live_base(db, kb_id)
    if body.name is not None:
        kb.name = body.name
    if body.description is not None:
        kb.description = body.description
    if body.embedding_model is not None and body.embedding_model != kb.embedding_model:
        chunks = (kb.freshness or {}).get("chunks", 0)
        internal = (kb.index_type or INTERNAL_INDEX_TYPE) == INTERNAL_INDEX_TYPE
        if chunks and not internal:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "this base is connected to an external vector index whose vectors were "
                "made with its current embedding model -- changing models would leave "
                "them incomparable. Delete and recreate it instead.",
            )
        kb.embedding_model = _embedding_model_for(
            body.embedding_model, require_local=require_local_reason(kb=kb)
        )
        if chunks:
            await reembed_knowledge_base(
                db,
                tenant_id=principal.tenant_id,
                kb=kb,
                limit=_REEMBED_BATCH,
                reset=True,
            )
    await db.flush()
    # Build the DTO from data already fetched, not a post-commit re-fetch: a
    # commit here unbinds the tenant GUC that RLS relies on (see
    # update_source), so any SELECT issued after it would 500 or return
    # nothing. `_grants_for`/`_linked_sources_for` must run before the commit
    # for the same reason.
    grants = await _grants_for(db)
    sources = await _linked_sources_for(db)
    dto = kb_to_dto(kb, *grants.get(kb.id, ([], [])), sources.get(kb.id, []))
    await db.commit()
    return dto


#: Chunks embedded per request. Bounded so one call stays well inside a request
#: timeout against a remote provider; the endpoint is idempotent, so a large
#: base is finished by calling it again until `remaining` is 0.
_REEMBED_BATCH = 200


class ReembedResultDTO(CamelModel):
    embedded: int
    remaining: int
    error: str | None = None


@router.post(
    "/knowledge/bases/{kb_id}/reembed",
    response_model=ReembedResultDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def reembed_base(
    kb_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> ReembedResultDTO:
    """Embed the base's chunks that have no vector yet, with its current
    embedding model -- e.g. documents ingested while the model was
    unreachable or not yet configured. Idempotent and tenant-scoped; does up
    to `_REEMBED_BATCH` chunks per call and reports how many are left."""
    kb = await _live_base(db, kb_id)
    if (kb.index_type or INTERNAL_INDEX_TYPE) != INTERNAL_INDEX_TYPE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "re-embedding is only for internal knowledge bases",
        )
    result = await reembed_knowledge_base(
        db, tenant_id=principal.tenant_id, kb=kb, limit=_REEMBED_BATCH
    )
    await db.commit()
    return ReembedResultDTO(**result)


@router.post(
    "/knowledge/bases/{kb_id}/documents",
    response_model=KnowledgeBaseDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def upload_document(
    kb_id: uuid.UUID,
    body: IngestDocumentRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> KnowledgeBaseDTO:
    await _live_base(db, kb_id)
    try:
        await ingest_document(
            db,
            tenant_id=principal.tenant_id,
            kb_id=kb_id,
            filename=body.filename,
            content=body.content,
            content_type=body.content_type,
        )
    except KnowledgeBaseNotFoundError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except IngestionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    kb = await db.get(m.KnowledgeBase, kb_id)
    assert kb is not None
    grants = await _grants_for(db)
    sources = await _linked_sources_for(db)
    return kb_to_dto(kb, *grants.get(kb.id, ([], [])), sources.get(kb.id, []))


@router.get(
    "/knowledge/sources",
    response_model=Page[DataSourceDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_sources(
    db: DbSession,
    principal: CurrentPrincipal,
    search: str | None = None,
    connector_type: str | None = Query(None, alias="connectorType"),
    group_by: str | None = None,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    # Retired sources keep their IngestionJob rows and their tombstones; they
    # do not keep their place in the default source list. Same flag, same
    # default and the same name as list_skills' -- one contract, everywhere a
    # SoftDeleteMixin model is listed.
    include_archived: bool = Query(False, alias="includeArchived"),
) -> Page[DataSourceDTO]:
    stmt = select(m.DataSource).where(m.DataSource.connector_type != CHAT_UPLOAD_CONNECTOR)
    if not include_archived:
        stmt = stmt.where(m.DataSource.deleted_at.is_(None))
    if connector_type:
        stmt = stmt.where(m.DataSource.connector_type == connector_type)
    stmt = apply_search(stmt, model=m.DataSource, columns=[m.DataSource.name], search=search)
    stmt = apply_group_order(
        stmt,
        model=m.DataSource,
        group_by=group_by,
        group_fields={"connectorType": m.DataSource.connector_type},
        default_order=m.DataSource.created_at,
    )
    rows, total = await paginate(db, stmt, limit=limit, offset=offset)
    jobs = await _source_jobs(db, [d.id for d in rows])
    connectors = await available_connectors(db, tenant_id=principal.tenant_id) if rows else {}
    carrying = [d.id for d in rows if carries_access(connectors.get(d.connector_type))]
    reports = await access_reports(
        db,
        tenant_id=principal.tenant_id,
        sources=rows,
        carrying=carrying,
        last_runs=jobs.last_runs,
    )
    return Page(
        items=[
            datasource_to_dto(
                d,
                jobs.last_stats.get(d.id),
                jobs.latest.get(d.id),
                last_access_sweep_status=jobs.sweep_status.get(d.id),
                access_report=reports.get(d.id),
            )
            for d in rows
        ],
        total_count=total,
    )


@dataclass
class _SourceJobs:
    #: Each source's most recent FINISHED content sync's stats: what it left out.
    last_stats: dict[uuid.UUID, dict[str, Any]] = field(default_factory=dict)
    #: Each source's newest content sync in ANY state, queued or running
    #: included, so the page can show and follow a sync in flight.
    latest: dict[uuid.UUID, tuple[uuid.UUID, str]] = field(default_factory=dict)
    #: The status of each source's newest access sweep.
    sweep_status: dict[uuid.UUID, str] = field(default_factory=dict)
    #: Each source's newest run that finished with something to report -- a
    #: content sync or an access sweep -- for the access report's reasons.
    last_runs: dict[uuid.UUID, FinishedRun] = field(default_factory=dict)


async def _source_jobs(db: DbSession, source_ids: list[uuid.UUID]) -> _SourceJobs:
    """One query each for the whole page, not one lookup per source. An access
    sweep (`ACCESS_SWEEP_JOB`) is no content sync: it neither replaces the last
    sync's report nor shows as a sync in flight."""
    out = _SourceJobs()
    if not source_ids:
        return out
    job = m.IngestionJob
    kind = job.stats["kind"].astext
    newest_first = (job.data_source_id, job.created_at.desc(), job.id.desc())
    finished = await db.execute(
        select(job.data_source_id, job.stats)
        .where(
            job.data_source_id.in_(source_ids),
            job.status.in_(("succeeded", "partial", "failed")),
            kind.is_distinct_from(ACCESS_SWEEP_JOB),
        )
        .distinct(job.data_source_id)
        .order_by(*newest_first)
    )
    out.last_stats = {sid: stats for sid, stats in finished.tuples().all()}
    newest = await db.execute(
        select(job.data_source_id, job.id, job.status)
        .where(job.data_source_id.in_(source_ids), kind.is_distinct_from(ACCESS_SWEEP_JOB))
        .distinct(job.data_source_id)
        .order_by(*newest_first)
    )
    out.latest = {sid: (jid, status) for sid, jid, status in newest.tuples().all()}
    sweeps = await db.execute(
        select(job.data_source_id, job.status)
        .where(job.data_source_id.in_(source_ids), kind == ACCESS_SWEEP_JOB)
        .distinct(job.data_source_id)
        .order_by(*newest_first)
    )
    out.sweep_status = {sid: status for sid, status in sweeps.tuples().all()}
    # A failed run's counts cover only what it got to, so reasons come from
    # runs that finished (fully or partly).
    for run_kind, is_kind in (
        ("sync", kind.is_distinct_from(ACCESS_SWEEP_JOB)),
        ("sweep", kind == ACCESS_SWEEP_JOB),
    ):
        reported = await db.execute(
            select(job.data_source_id, job.stats, job.updated_at)
            .where(
                job.data_source_id.in_(source_ids),
                job.status.in_(("succeeded", "partial")),
                is_kind,
            )
            .distinct(job.data_source_id)
            .order_by(job.data_source_id, job.updated_at.desc(), job.id.desc())
        )
        for sid, stats, finished_at in reported.tuples().all():
            known = out.last_runs.get(sid)
            if known is None or finished_at > known.finished_at:
                out.last_runs[sid] = FinishedRun(
                    kind=run_kind, finished_at=finished_at, stats=stats or {}
                )
    return out


@router.post(
    "/knowledge/sources",
    response_model=DataSourceDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def create_source(
    body: CreateSourceRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> DataSourceDTO:
    # Shared with the plugin setup form's own source creation
    # (api/v1/capas.py), which was building the row by hand and running
    # neither check. See oc8/knowledge/sources.py.
    if body.oauth_connection_id is not None:
        conn = await db.get(m.OAuthConnection, body.oauth_connection_id)
        if conn is None or conn.tenant_id != principal.tenant_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "oauth connection not found")
        if conn.owner_member_id is not None:
            # A knowledge base is the organisation's; indexing somebody's own
            # mailbox or drive into it would publish it to every reader.
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "a personal connection cannot feed a knowledge base; "
                "use an organisation connection",
            )
    try:
        connector = await validate_source_config(
            db,
            tenant_id=principal.tenant_id,
            connector_type=body.connector_type,
            config=body.config,
            oauth_connection_id=body.oauth_connection_id,
        )
    except ConnectorError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    except SourceRejected as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    ds = m.DataSource(
        tenant_id=principal.tenant_id,
        connector_type=body.connector_type,
        name=body.name,
        config=body.config,
        classification=body.classification,
        oauth_connection_id=body.oauth_connection_id,
        connected=True,
        # A new source of a connector that carries access lists follows them
        # from the start; existing sources stay as they are until an admin
        # turns it on.
        follow_source_access=carries_access(connector),
    )
    db.add(ds)
    await db.flush()
    await db.commit()
    return datasource_to_dto(ds)


@router.patch(
    "/knowledge/sources/{source_id}",
    response_model=DataSourceDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def update_source(
    source_id: uuid.UUID,
    body: UpdateSourceRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> DataSourceDTO:
    """Edit a source's name, classification, schedule or config. Not the DELETE
    below: that one is irreversible by design (§12.5.1 -- an operator DELETE
    destroys the source's content immediately).

    `config` is MERGED into the stored config, and the merged result is
    validated exactly as at creation -- including that no `x-oc8-picker`
    property is left empty -- before ANY field of the request is applied, so a
    400 leaves the row untouched. When the edit changes a picker property (the
    source's selected scope), it records a `knowledge.source_scope_changed`
    audit event with the picker values before and after, and flags the cursor
    with who made it; the next sync then drops whatever the new selection
    leaves out (oc8/knowledge/scope_prune.py)."""
    ds = await _live_source(db, source_id, principal.tenant_id)
    # Both schedules are read before anything is applied, like `config` below:
    # an expression the scheduler cannot read would never fire, silently.
    for label, expression in (
        ("scheduleCron", body.schedule_cron),
        ("accessScheduleCron", body.access_schedule_cron),
    ):
        if expression:
            try:
                valid_cron(expression)
            except ValueError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{label}: {exc}") from exc
    # Following access is checked before anything is applied too: only a
    # connector that hands over who may read each document can be followed.
    follow = body.follow_source_access
    if follow is not None and follow == ds.follow_source_access:
        follow = None
    # Likewise who sees its organisation-wide documents: a read-time setting,
    # so it touches no stored list.
    org_wide = body.org_wide_without_sign_in
    if org_wide is not None and org_wide == ds.org_wide_without_sign_in:
        org_wide = None
    follow_connector: Any = None
    for label, turned_on in (("followSourceAccess", follow), ("orgWideWithoutSignIn", org_wide)):
        if not turned_on:
            continue
        if follow_connector is None:
            try:
                follow_connector = await resolve_connector(
                    db, tenant_id=principal.tenant_id, type_id=ds.connector_type
                )
            except ConnectorError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        if not carries_access(follow_connector):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"{label}: this source's connector does not say who may read its documents",
            )
    if follow is not None:
        # Both ways, before any other write (the order a sync takes: its access
        # rows, then the source row). Turned off, nothing keeps the lists
        # current, so turned on again they could be wider than the source by
        # then; and a sync or sweep in flight across the switch may still
        # write one after this. Each document is hidden until its permissions
        # are read again. In this request's transaction, with the flag and its
        # audit event.
        await db.execute(
            delete(m.KbDocumentAccess).where(
                m.KbDocumentAccess.tenant_id == ds.tenant_id,
                m.KbDocumentAccess.data_source_id == ds.id,
            )
        )
    if body.config is not None:
        # Validated BEFORE anything is applied, so a refusal leaves the row
        # exactly as it was: the edit drawer must not be able to save a config
        # the connector would have refused at creation.
        before = dict(ds.config or {})
        merged = {**before, **body.config}
        try:
            connector = await validate_source_config(
                db,
                tenant_id=principal.tenant_id,
                connector_type=ds.connector_type,
                config=merged,
                oauth_connection_id=ds.oauth_connection_id,
            )
        except (ConnectorError, SourceRejected) as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
        changes = picker_changes(connector.config_schema, before, merged)
        if changes:
            # The next sync prunes what the new selection leaves out, at once --
            # see oc8/knowledge/scope_prune.py for why this skips reconcile.
            # Merged into the cursor as it is NOW, under the row lock: the copy
            # loaded with the row may predate a sync's digests, and writing it
            # back would undo them.
            await db.refresh(ds, ["cursor"], with_for_update=True)
            ds.cursor = {**(ds.cursor or {}), SCOPE_FLAG: scope_flag(principal)}
            await record_scope_change(db, principal=principal, data_source=ds, changes=changes)
        ds.config = merged
    if body.name is not None:
        ds.name = body.name
    if body.classification is not None:
        ds.classification = body.classification
    if body.schedule_cron is not None:
        ds.schedule_cron = body.schedule_cron or None
    if body.access_schedule_cron is not None:
        ds.access_schedule_cron = body.access_schedule_cron or None
    if org_wide is not None:
        await _record_source_org_wide_change(db, principal=principal, data_source=ds, to=org_wide)
        ds.org_wide_without_sign_in = org_wide
    sweep_job: m.IngestionJob | None = None
    sync_jobs: list[m.IngestionJob] = []
    if follow is not None:
        await _record_source_access_change(db, principal=principal, data_source=ds, to=follow)
        ds.follow_source_access = follow
        if follow and callable(getattr(follow_connector, "sweep_access", None)):
            sweep_job = await _queue_access_sweep(db, ds)
        if follow:
            # And a content sync per base: content ingested before its version
            # was recorded (`chunk_metadata["content_hash"]`) cannot take a
            # swept list in full, so only its re-ingest gives it one.
            sync_jobs = await content_sync_jobs(
                db, ds, now=dt.datetime.now(tz=dt.UTC), trigger=JOB_TRIGGER_ACCESS_SWEEP
            )
            db.add_all(sync_jobs)
    await db.flush()
    # Build the DTO from the in-memory object, not a post-commit re-fetch: a
    # commit here unbinds the tenant GUC that RLS relies on (see create_source,
    # sync_source), so any SELECT issued after it would 500 or return nothing.
    dto = datasource_to_dto(ds, last_access_sweep_status=sweep_job.status if sweep_job else None)
    await db.commit()
    for job in ([sweep_job] if sweep_job is not None else []) + sync_jobs:
        try:
            await get_ingestion_queue().enqueue(run_id=job.id, tenant_id=principal.tenant_id)
        except Exception:
            # The job stays queued; the schedule fails it once stale and queues
            # the next one (`knowledge.schedule`).
            logger.warning("could not enqueue ingestion job %s", job.id, exc_info=True)
    return dto


SOURCE_ACCESS_CHANGED = "knowledge.source_access_changed"


async def _record_source_access_change(
    db: DbSession, *, principal: Principal, data_source: m.DataSource, to: bool
) -> None:
    """Stage the audit event for turning `follow_source_access` on or off."""
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=as_uuid(principal.subject),
        category=AUDIT_CATEGORY,
        action=SOURCE_ACCESS_CHANGED,
        resource={
            "data_source_id": str(data_source.id),
            "from": bool(data_source.follow_source_access),
            "to": to,
        },
        decision="allow",
        reason="an operator changed whether the source's permissions are followed",
        principal=principal,
    )


SOURCE_ORG_WIDE_CHANGED = "knowledge.source_org_wide_changed"


async def _record_source_org_wide_change(
    db: DbSession, *, principal: Principal, data_source: m.DataSource, to: bool
) -> None:
    """Stage the audit event for turning `org_wide_without_sign_in` on or off."""
    await append_event(
        db,
        tenant_id=principal.tenant_id,
        actor_type="operator",
        actor_id=as_uuid(principal.subject),
        category=AUDIT_CATEGORY,
        action=SOURCE_ORG_WIDE_CHANGED,
        resource={
            "data_source_id": str(data_source.id),
            "from": bool(data_source.org_wide_without_sign_in),
            "to": to,
        },
        decision="allow",
        reason=(
            "an operator changed whether the source's organisation-wide documents "
            "reach people and runs its own login does not confirm"
        ),
        principal=principal,
    )


async def _queue_access_sweep(db: DbSession, ds: m.DataSource) -> m.IngestionJob | None:
    """Queue a read of the permissions of everything the source already holds,
    right after it starts following access. Until then those documents have no
    stored list and stay hidden; a content sync skips content it already holds
    (it is queued too, for content held without its version). None when it
    holds nothing yet (the first sync reads them) or a sweep is already queued
    or running."""
    if not await bases_fed_by(db, tenant_id=ds.tenant_id, data_source_id=ds.id):
        return None
    active = await db.scalar(
        select(m.IngestionJob.id)
        .where(
            m.IngestionJob.tenant_id == ds.tenant_id,
            m.IngestionJob.data_source_id == ds.id,
            m.IngestionJob.status.in_(("queued", "running")),
            m.IngestionJob.stats["kind"].astext == ACCESS_SWEEP_JOB,
        )
        .limit(1)
    )
    if active is not None:
        return None
    job = m.IngestionJob(
        tenant_id=ds.tenant_id,
        data_source_id=ds.id,
        kb_id=None,
        status="queued",
        trigger=JOB_TRIGGER_ACCESS_SWEEP,
        stats={"kind": ACCESS_SWEEP_JOB},
    )
    db.add(job)
    return job


# ------------------------------------------------------------------ run log
#
# Every sync and access sweep is an `IngestionJob`; these list them for a
# source and for a base, newest first, with when the schedule fires next.


async def _run_page(
    db: DbSession,
    *,
    tenant_id: uuid.UUID,
    where: ColumnElement[bool],
    sources: list[m.DataSource],
    limit: int,
    offset: int,
) -> SyncRunPageDTO:
    stmt = (
        select(m.IngestionJob)
        .where(m.IngestionJob.tenant_id == tenant_id, where)
        .order_by(m.IngestionJob.created_at.desc(), m.IngestionJob.id.desc())
    )
    jobs, total = await paginate(db, stmt, limit=limit, offset=offset)
    source_ids = {job.data_source_id for job in jobs} - {ds.id for ds in sources}
    names = {ds.id: ds.name for ds in sources}
    if source_ids:
        rows = await db.execute(
            select(m.DataSource.id, m.DataSource.name).where(m.DataSource.id.in_(source_ids))
        )
        names.update({row.id: row.name for row in rows})
    kb_ids = {job.kb_id for job in jobs if job.kb_id is not None}
    kb_names: dict[uuid.UUID, str] = {}
    if kb_ids:
        rows = await db.execute(
            select(m.KnowledgeBase.id, m.KnowledgeBase.name).where(m.KnowledgeBase.id.in_(kb_ids))
        )
        kb_names = {row.id: row.name for row in rows}
    # When the schedule fires next belongs to the head of the log: asked for
    # on the first page only, and not for an organisation that may not run
    # background work. The connectors are resolved once for every source.
    upcoming: list[NextRuns] = []
    if offset == 0 and sources and await tenant_may_run(tenant_id):
        now = dt.datetime.now(tz=dt.UTC)
        timezone = await organisation_timezone(db, tenant_id)
        connectors = await available_connectors(db, tenant_id=tenant_id)
        upcoming = [
            await next_runs(db, ds, timezone=timezone, now=now, connectors=connectors)
            for ds in sources
        ]
    return SyncRunPageDTO(
        items=[
            sync_run_to_dto(
                job,
                source_name=names.get(job.data_source_id, ""),
                kb_name=kb_names.get(job.kb_id) if job.kb_id is not None else None,
            )
            for job in jobs
        ],
        total_count=total,
        next_run_at=_earliest(upcoming, "sync"),
        next_access_sweep_at=_earliest(upcoming, "access_sweep"),
    )


def _earliest(upcoming: list[NextRuns], which: str) -> dt.datetime | None:
    times = [t for t in (getattr(n, which) for n in upcoming) if t is not None]
    return min(times) if times else None


@router.get(
    "/knowledge/sources/{source_id}/runs",
    response_model=SyncRunPageDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_source_runs(
    source_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> SyncRunPageDTO:
    """The source's syncs and access sweeps, newest first, and when its
    schedules fire next (organisation time, `knowledge.schedule`)."""
    ds = await _live_source(db, source_id, principal.tenant_id)
    return await _run_page(
        db,
        tenant_id=principal.tenant_id,
        where=m.IngestionJob.data_source_id == ds.id,
        sources=[ds],
        limit=limit,
        offset=offset,
    )


@router.get(
    "/knowledge/bases/{kb_id}/runs",
    response_model=SyncRunPageDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_base_runs(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> SyncRunPageDTO:
    """The base's syncs, and the access sweeps of the sources feeding it (a
    sweep names no base: it covers every base its source feeds). Its next run
    is the earliest among those sources'."""
    kb = await _live_base(db, kb_id)
    feeding = await sources_feeding(db, tenant_id=principal.tenant_id, kb_id=kb.id)
    sources: list[m.DataSource] = []
    # A base on an external index is never synced: no schedule fires into it.
    if feeding and (kb.index_type or INTERNAL_INDEX_TYPE) == INTERNAL_INDEX_TYPE:
        rows = await db.execute(
            select(m.DataSource).where(
                m.DataSource.id.in_(feeding), m.DataSource.deleted_at.is_(None)
            )
        )
        sources = list(rows.scalars().all())
    where = m.IngestionJob.kb_id == kb.id
    if feeding:
        where = or_(
            where,
            and_(m.IngestionJob.kb_id.is_(None), m.IngestionJob.data_source_id.in_(feeding)),
        )
    return await _run_page(
        db,
        tenant_id=principal.tenant_id,
        where=where,
        sources=sources,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/knowledge/sources/{source_id}/preview",
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def preview_source(
    source_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> dict[str, object]:
    ds = await db.get(m.DataSource, source_id)
    if (
        ds is None
        or ds.tenant_id != principal.tenant_id
        or ds.connector_type == CHAT_UPLOAD_CONNECTOR
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
    try:
        connector = await resolve_connector(
            db, tenant_id=principal.tenant_id, type_id=ds.connector_type
        )
        items = await connector.discover(
            ds.config,
            SourceAuthContext(
                db, tenant_id=principal.tenant_id, connection_id=ds.oauth_connection_id
            ),
        )
        sample_text = ""
        if items:
            uri = items[0].uri
            if urlparse(uri).scheme in ("http", "https"):
                raw_text, ctype = await safe_fetch(uri)
                try:
                    sample_text = extract_text(content=raw_text, content_type=ctype)[:2000]
                except IngestionError:
                    # Unsupported sample content-type (e.g. application/json):
                    # still return the discovered items, just without a preview.
                    sample_text = ""
    except ConnectorError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"items": [{"uri": i.uri, "title": i.title} for i in items], "sampleText": sample_text}


@router.post(
    "/knowledge/sources/{source_id}/sync",
    response_model=IngestionJobDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def sync_source(
    source_id: uuid.UUID,
    body: SyncSourceRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> IngestionJobDTO:
    # A deleted source is refused here and again in `worker.ingest_job`: a sync
    # started after the tombstones landed would re-ingest straight back into the
    # base the operator just cleared.
    ds = await _live_source(db, source_id, principal.tenant_id)
    kb = await _live_base(db, body.kb_id)
    if (kb.index_type or INTERNAL_INDEX_TYPE) != INTERNAL_INDEX_TYPE:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "this knowledge base is connected to an external vector index — sync is not supported",
        )

    job = m.IngestionJob(
        tenant_id=principal.tenant_id,
        data_source_id=ds.id,
        kb_id=body.kb_id,
        status="queued",
        trigger=JOB_TRIGGER_MANUAL,
    )
    db.add(job)
    await db.flush()
    # Commit before enqueue: the worker's XREADGROUP can fire instantly, so the
    # queued row must be durable first (mirrors runtime.intake.enqueue_run).
    await db.commit()
    await get_ingestion_queue().enqueue(run_id=job.id, tenant_id=principal.tenant_id)
    return ingestion_job_to_dto(job)


# ------------------------------------------------------------------ removal
#
# Until these five routes existed a customer could put a document into a
# knowledge base and never take it out: there was no DELETE anywhere on the
# knowledge API, so the only removal path in the product was raw SQL against
# `kb_chunk`. They are also the whole answer for a GDPR-shaped request --
# nothing schedules a sync, so the reconciliation sweep may never fire for a
# given source.
#
# `sourceUri` is a QUERY parameter, not a path segment: `upload://a/b` has
# slashes and a URI in a path is an encoding minefield. `dataSourceId` is
# optional and NARROWING -- omitted, it reaches every source's copy of that URI
# in that base, including pre-0045 rows whose provenance the migration honestly
# refused to guess, and the response reports the blast radius.


async def _caller_viewer(db: DbSession, principal: Principal) -> Viewer:
    """Who is asking, for what a source hides: only an operator is a member.
    An agent or plugin principal may carry a member's subject without being
    that person, so it sees what the whole organisation may."""
    if principal.kind != "operator":
        return Viewer(member_id=None)
    return Viewer(member_id=await member_id_for_principal(db, principal))


@router.get(
    "/knowledge/bases/{kb_id}/documents",
    response_model=list[KnowledgeDocumentDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def list_kb_documents(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    include_deleted: bool = Query(False, alias="includeDeleted"),
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
) -> list[KnowledgeDocumentDTO]:
    """What this base holds, one row per document.

    It ships with the DELETE below rather than after it: `source_uri` appears in
    no other DTO, response or frontend file, and for an upload it carries a uuid
    the server invented -- so on its own the delete route would be addressable
    by nobody.
    """
    await _live_base(db, kb_id)
    viewer = await _caller_viewer(db, principal)
    access = await source_access_condition(
        db, tenant_id=principal.tenant_id, kb_ids={kb_id}, viewer=viewer
    )
    docs = await list_documents(
        db,
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        include_deleted=include_deleted,
        limit=limit,
        offset=offset,
        access=access,
    )
    if access is not None:
        dropped = (
            await live_check(
                db,
                tenant_id=principal.tenant_id,
                viewer=viewer,
                documents=[(d.data_source_id, d.source_uri) for d in docs],
            )
        ).dropped
        docs = [d for d in docs if (d.data_source_id, d.source_uri) not in dropped]
    return [knowledge_document_to_dto(d) for d in docs]


@router.get(
    "/knowledge/bases/{kb_id}/chunks",
    response_model=KbChunkPageDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def list_kb_chunks(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    search: str | None = None,
    source_uri: str | None = Query(None, alias="sourceUri"),
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> KbChunkPageDTO:
    """What a base actually knows, chunk by chunk. Gated at MANAGE, not VIEW --
    see this plan's Global Constraints for why no per-chunk classification
    filter exists yet. Chunks of a source that follows access are listed only
    if the caller may open the document at the source; `hiddenBySourceAccess`
    counts the rest. The page's top documents of such a source are confirmed
    with the source live (`live_check`); one it does not confirm counts as
    hidden."""
    await _live_base(db, kb_id)
    viewer = await _caller_viewer(db, principal)
    access = await source_access_condition(
        db, tenant_id=principal.tenant_id, kb_ids={kb_id}, viewer=viewer
    )
    rows, total, hidden = await list_chunks(
        db,
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        search=search,
        source_uri=source_uri,
        limit=limit,
        offset=offset,
        access=access,
    )
    if access is not None:
        # The page's documents the source does not confirm for the caller go
        # the way of the stored filter's: counted as hidden, never shown.
        dropped = (
            await live_check(
                db,
                tenant_id=principal.tenant_id,
                viewer=viewer,
                documents=[(r.data_source_id, r.source_uri) for r in rows],
            )
        ).dropped
        shown = [r for r in rows if (r.data_source_id, r.source_uri) not in dropped]
        total -= len(rows) - len(shown)
        hidden += len(rows) - len(shown)
        rows = shown
    hint = (
        await source_access_hint(
            db,
            viewer=viewer,
            data_sources=await _following_sources_in(db, principal.tenant_id, {kb_id}),
        )
        if access is not None
        else None
    )
    return KbChunkPageDTO(
        items=[chunk_to_dto(r) for r in rows],
        total_count=total,
        hidden_by_source_access=hidden,
        source_access_hint=(
            SourceAccessHintDTO(plugin=hint.plugin, connect_provider=hint.connect_provider)
            if hint is not None
            else None
        ),
    )


async def _following_sources_in(
    db: DbSession, tenant_id: uuid.UUID, kb_ids: set[uuid.UUID]
) -> list[m.DataSource]:
    """The live sources that follow access and hold stored lists in these bases."""
    if not kb_ids:
        return []
    held = (
        select(m.KbDocumentAccess.data_source_id)
        .where(
            m.KbDocumentAccess.tenant_id == tenant_id,
            m.KbDocumentAccess.kb_id.in_(sorted(kb_ids)),
        )
        .distinct()
    )
    return list(
        (
            await db.execute(
                select(m.DataSource)
                .where(
                    m.DataSource.tenant_id == tenant_id,
                    m.DataSource.id.in_(held),
                    m.DataSource.follow_source_access.is_(True),
                    m.DataSource.deleted_at.is_(None),
                )
                .order_by(m.DataSource.created_at)
            )
        )
        .scalars()
        .all()
    )


class AgentAccessHintDTO(CamelModel):
    """For a person chatting with an agent: connect your own login here to see
    what the agent's knowledge bases hold that is shared with you."""

    source_access_hint: SourceAccessHintDTO | None = None


@router.get("/knowledge/agents/{agent_id}/access-hint", response_model=AgentAccessHintDTO)
async def agent_access_hint(
    request: Request,
    agent_id: uuid.UUID,
    db: DbSession,
    actor: Annotated[
        HumanActor, Depends(require_departmental(perm(AGENT, VIEW), or_tenant_wide=COPILOT_USE))
    ],
) -> AgentAccessHintDTO:
    """Whether the caller lacks their own login at a source that follows
    access in a base the agent searches. Admitted like the chat itself
    (`reachable_chat_agent`), so every member who can talk to the agent can
    ask, and nobody learns about an agent they cannot reach. It names only a
    provider, nothing of the bases or documents."""
    authority = await authority_for_principal(request, db, actor.principal)
    agent = await reachable_chat_agent(
        db, authority=authority, scope=actor.scope, agent_id=agent_id
    )
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "agent not found")
    sources = await _following_sources_in(
        db, actor.principal.tenant_id, await granted_kb_ids(db, agent=agent)
    )
    hint = await source_access_hint(
        db, viewer=Viewer(member_id=actor.member.id), data_sources=sources
    )
    return AgentAccessHintDTO(
        source_access_hint=(
            SourceAccessHintDTO(plugin=hint.plugin, connect_provider=hint.connect_provider)
            if hint is not None
            else None
        )
    )


@router.get(
    "/knowledge/bases/{kb_id}/chunks/{chunk_id}/similar",
    response_model=list[SimilarChunkDTO],
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def get_similar_chunks(
    kb_id: uuid.UUID,
    chunk_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> list[SimilarChunkDTO]:
    """The chunks nearest to one chunk by cosine similarity, same KB, live
    only. Gated at MANAGE like the listing route above."""
    await _live_base(db, kb_id)
    rows = await similar_chunks(
        db,
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        chunk_id=chunk_id,
        viewer=await _caller_viewer(db, principal),
    )
    if rows is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "chunk not found")
    return [similar_chunk_to_dto(r) for r in rows]


async def _purge_department_cache(tenant_id: uuid.UUID) -> None:
    """Drop this tenant's department prompt-cache after an OPERATOR-irreversible
    deletion. A cached agent answer generated from content that has just been
    destroyed must not keep being served for the rest of its 24h TTL, and the
    cache has no per-chunk invalidation to do anything finer.

    Best-effort and fail-open on purpose: the deletion is already committed and
    irreversible either way, so a Redis failure must never turn into an error
    response for something that already happened. Kept out of
    `oc8.knowledge.tombstone`, which stays a pure-DB, infra-free layer whose
    functions are flush-only -- the commit, and therefore this, belong to the
    caller at the edge of the request."""
    try:
        await purge_tenant(tenant_id)
    except Exception:
        logger.warning("department cache purge failed after operator deletion", exc_info=True)


@router.delete(
    "/knowledge/bases/{kb_id}/documents",
    response_model=DocumentRemovalDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def delete_kb_document(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    source_uri: str = Query(..., alias="sourceUri"),
    data_source_id: uuid.UUID | None = Query(None, alias="dataSourceId"),
) -> DocumentRemovalDTO:
    """Erase one document. A human named the object, so this is irreversible:
    the content is destroyed in the same transaction that tombstones it and the
    digest of what was destroyed goes into the tenant's hash chain."""
    await _live_base(db, kb_id)
    removal = await tombstone_document(
        db,
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        data_source_id=data_source_id,
        source_uri=source_uri,
        reason=OPERATOR_DELETE,
        reduce_now=True,
        now=dt.datetime.now(tz=dt.UTC),
        principal=principal,
    )
    if removal is None:
        # 404 rather than 204 on a URI that matched nothing: "it's gone" and
        # "you typed it wrong" must not be the same answer, and a success here
        # would have appended a permanent, unrepairable ledger row claiming a
        # deletion that never happened.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "document not found")
    # Committed here, not by the caller: `tombstone_document` is flush-only
    # because the tenant GUC that backs RLS is transaction-local, so the commit
    # belongs at the edge of the request (same as create_source and sync_source).
    await db.commit()
    await _purge_department_cache(principal.tenant_id)
    return DocumentRemovalDTO(
        source_uri=source_uri,
        sources_touched=removal.sources,
        documents=removal.documents,
        chunks=removal.chunks,
        sha256=removal.sha256,
        audit_seq=removal.audit_seq,
    )


@router.post(
    "/knowledge/bases/{kb_id}/documents/restore",
    response_model=DocumentRestoreDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def restore_kb_document(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
    source_uri: str = Query(..., alias="sourceUri"),
    data_source_id: uuid.UUID | None = Query(None, alias="dataSourceId"),
) -> DocumentRestoreDTO:
    """Undo a deletion the system INFERRED, within its grace window.

    Only un-reduced tombstones are reachable, which by construction means the
    reason was `source_absent` or `superseded`. An operator delete has nothing
    left to bring back, and answers 404 like any other URI that matches nothing.
    """
    await _live_base(db, kb_id)
    chunks = await restore_document(
        db,
        tenant_id=principal.tenant_id,
        kb_id=kb_id,
        data_source_id=data_source_id,
        source_uri=source_uri,
        now=dt.datetime.now(tz=dt.UTC),
        principal=principal,
    )
    if chunks == 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no restorable document")
    await db.commit()
    return DocumentRestoreDTO(source_uri=source_uri, chunks=chunks)


@router.delete(
    "/knowledge/sources/{source_id}",
    response_model=SourceRemovalDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def delete_source(
    source_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> SourceRemovalDTO:
    """Erase everything one source ever ingested, and retire the source."""
    ds = await _live_source(db, source_id, principal.tenant_id)
    removal = await tombstone_source(
        db,
        tenant_id=principal.tenant_id,
        data_source=ds,
        now=dt.datetime.now(tz=dt.UTC),
        principal=principal,
    )
    await db.commit()
    await _purge_department_cache(principal.tenant_id)
    return SourceRemovalDTO(
        source_id=str(source_id),
        documents=removal.documents,
        chunks=removal.chunks,
        sha256=removal.sha256,
        audit_seq=removal.audit_seq,
    )


@router.delete(
    "/knowledge/bases/{kb_id}/sources/{source_id}",
    response_model=SourceUnlinkedFromBaseDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def unlink_source(
    kb_id: uuid.UUID,
    source_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> SourceUnlinkedFromBaseDTO:
    """Remove one source's content from one base -- the reverse of
    `POST /knowledge/sources/{id}/sync`'s `kbId` body param, which is today
    the only way a source is ever added to a base. Neither the source nor
    the base is deleted; both remain usable everywhere else they already
    were. A no-op (200, all-zero receipt) if this pair was never linked or
    was already unlinked -- not a 404 -- an operator retry or double-click
    must not surface as an error for an action that already succeeded."""
    kb = await _live_base(db, kb_id)
    ds = await _live_source(db, source_id, principal.tenant_id)
    removal = await unlink_source_from_base(
        db,
        tenant_id=principal.tenant_id,
        kb=kb,
        data_source=ds,
        now=dt.datetime.now(tz=dt.UTC),
        principal=principal,
    )
    await db.commit()
    await _purge_department_cache(principal.tenant_id)
    return SourceUnlinkedFromBaseDTO(
        kb_id=str(kb_id),
        data_source_id=str(source_id),
        documents=removal.documents,
        chunks=removal.chunks,
        sha256=removal.sha256,
        audit_seq=removal.audit_seq,
    )


@router.delete(
    "/knowledge/bases/{kb_id}",
    response_model=BaseRemovalDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def delete_base(
    kb_id: uuid.UUID,
    db: DbSession,
    principal: CurrentPrincipal,
) -> BaseRemovalDTO:
    """Erase a whole knowledge base, whichever sources fed it. Its grants go with
    it: a grant is an access rule, not a record, and `_grants_for` reads every
    grant unconditionally, so a dangling one is an authz hazard."""
    kb = await _live_base(db, kb_id)
    removal = await tombstone_base(
        db,
        tenant_id=principal.tenant_id,
        kb=kb,
        now=dt.datetime.now(tz=dt.UTC),
        principal=principal,
    )
    await db.commit()
    await _purge_department_cache(principal.tenant_id)
    return BaseRemovalDTO(
        kb_id=str(kb_id),
        documents=removal.documents,
        chunks=removal.chunks,
        sha256=removal.sha256,
        audit_seq=removal.audit_seq,
    )


@router.get(
    "/knowledge/jobs/{job_id}",
    response_model=IngestionJobDTO,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, VIEW)))],
)
async def get_ingestion_job(
    job_id: uuid.UUID, db: DbSession, principal: CurrentPrincipal
) -> IngestionJobDTO:
    job = await db.get(m.IngestionJob, job_id)
    if job is None or job.tenant_id != principal.tenant_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ingestion job not found")
    kb = await db.get(m.KnowledgeBase, job.kb_id) if job.kb_id is not None else None
    source = await db.get(m.DataSource, job.data_source_id)
    if (kb is not None and kb.kind != KB_KIND_SHARED) or (
        source is not None and source.connector_type == CHAT_UPLOAD_CONNECTOR
    ):
        # A job filling a chat's own base is that chat's business -- told by
        # its source too, so a job whose base is gone stays hidden as well.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "ingestion job not found")
    return ingestion_job_to_dto(job)


@router.post(
    "/knowledge/grants",
    response_model=GrantDTO,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission(perm(KNOWLEDGE, MANAGE)))],
)
async def create_grant(
    body: CreateGrantRequest,
    db: DbSession,
    principal: CurrentPrincipal,
) -> GrantDTO:
    # `_live_base`, not a bare `db.get`: `tombstone_base` hard-DELETEs a deleted
    # base's grants precisely because a dangling grant is an authz hazard, and
    # this route was measured re-creating them on the corpse -- 201, on a base
    # nothing else in the product will admit exists.
    await _live_base(db, body.kb_id)
    grantee: m.Department | m.Agent | None
    if body.grantee_type == "department":
        grantee = await db.get(m.Department, body.grantee_id)
    else:
        grantee = await db.get(m.Agent, body.grantee_id)
    if grantee is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{body.grantee_type} not found")

    existing = (
        await db.execute(
            select(m.KnowledgeGrant).where(
                m.KnowledgeGrant.kb_id == body.kb_id,
                m.KnowledgeGrant.grantee_type == body.grantee_type,
                m.KnowledgeGrant.grantee_id == body.grantee_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return GrantDTO(
            id=str(existing.id),
            kb_id=str(existing.kb_id),
            grantee_type=existing.grantee_type,
            grantee_id=str(existing.grantee_id),
        )

    grant = m.KnowledgeGrant(
        tenant_id=principal.tenant_id,
        kb_id=body.kb_id,
        grantee_type=body.grantee_type,
        grantee_id=body.grantee_id,
    )
    db.add(grant)
    await db.flush()
    return GrantDTO(
        id=str(grant.id),
        kb_id=str(grant.kb_id),
        grantee_type=grant.grantee_type,
        grantee_id=str(grant.grantee_id),
    )
