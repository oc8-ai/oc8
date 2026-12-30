# backend/src/oc8/knowledge/retrieval.py
"""Access-scoped KB retrieval (§11.4-11.5): hybrid search over granted KBs.

Internal bases query ``kb_chunk`` twice -- by cosine distance and by full text
(``websearch_to_tsquery('simple', q)``, which finds an invoice number or an
article code verbatim where cosine finds only what sounds alike). External
bases (``index_type`` ≠ ``internal``) dispatch to a capa ``VectorIndex``. Every
ranked list is fused with reciprocal rank fusion; all paths share grants,
classification clearance, and the token budget.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, exists, false, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.authz import Effect, classification_rule, effective_cleared_classes
from oc8.authz.authority import authority_for_member
from oc8.authz.permissions import KNOWLEDGE, VIEW, perm
from oc8.departments.personal import live_department_owner
from oc8.departments.repo import member_departments
from oc8.knowledge.access import (
    NOTHING_DROPPED,
    TENANT_ONLY,
    UNCONFIRMED_NOTE,
    Viewer,
    live_check,
    principals_by_source,
)
from oc8.knowledge.chunks import live_chunks
from oc8.knowledge.connectors.context import SourceAuthContext
from oc8.knowledge.embedding_policy import (
    LOCAL_AGENT_REASON,
    RESTRICTED_RUN_REASON,
    agent_runs_locally,
    holds_restricted,
    require_local_reason,
    strictest,
)
from oc8.knowledge.vector_indexes.base import VectorIndexError
from oc8.knowledge.vector_indexes.registry import INTERNAL_INDEX_TYPE, resolve_vector_index
from oc8.modelrouter import EmbeddingMustStayLocal, EmbeddingUnavailable, get_model_router
from oc8.models.knowledge import KB_KIND_SHARED

logger = logging.getLogger(__name__)

KB_TOKEN_BUDGET = 1200
_CANDIDATE_LIMIT = 50
SIMILAR_CHUNKS_LIMIT = 5
#: Reciprocal rank fusion constant: a hit at rank r in a list adds 1 / (k + r).
RRF_K = 60
#: Rows an HNSW scan of `kb_chunk.embedding` (migration 0143) hands back before
#: the tenant/base/source filter. At pgvector's default of 40 a base whose
#: nearest rows sit among other bases' rows got fewer than `_CANDIDATE_LIMIT`
#: candidates, or none, where the exact scan before the index found them all.
HNSW_EF_SEARCH = 4 * _CANDIDATE_LIMIT
#: A base with at least this many live chunks is searched through the HNSW
#: index first. Up to a few tens of thousands of chunks the planner prices
#: reading the whole base and sorting it below the index scan, and is wrong by
#: a wide margin: every row's vector is fetched and compared (measured: 120 ms
#: for 10,000 chunks against 3 ms through the index), once per base and
#: search. Below this size the whole base is read faster than the index is
#: walked for it.
INDEX_MIN_CHUNKS = 1000
#: How long a base stays off the index after the index found it too few
#: candidates (its rows are too thin a share of the index, or carry no
#: vectors): each such attempt walks the index for nothing.
_INDEX_RETRY_SECONDS = 600.0
#: base id -> `time.monotonic()` until which it is searched without the index.
_index_skipped_until: dict[uuid.UUID, float] = {}
#: pgvector's version as `(major, minor)`, read once per process: `None` until
#: read, `()` when the extension is absent.
_pgvector_version: tuple[int, ...] | None = None
#: A question full-text search can use at all; without a word character
#: `websearch_to_tsquery` yields an empty query (and a NOTICE per base).
_HAS_WORD = re.compile(r"\w")

#: Up to this many words, a question is searched as written: it is a few
#: keywords ("Kündigungsfrist Jahresvertrag"), and every one of them matters.
KEYWORD_QUERY_MAX_WORDS = 3
_TERM = re.compile(r'"[^"]+"|\S+')
_EDGE_PUNCTUATION = "?!.,;:()[]{}<>'`“”„«»-"


def _is_exact_term(word: str) -> bool:
    """A word worth finding verbatim: it holds a digit (an invoice number, an
    article code, a date) or is written in capitals (an abbreviation)."""
    return any(ch.isdigit() for ch in word) or (
        len(word) >= 2 and any(ch.isalpha() for ch in word) and word.isupper()
    )


def full_text_query(question: str) -> str:
    """What the full-text half of a search looks for, in `websearch_to_tsquery`
    syntax; empty when it has nothing to look for.

    `websearch_to_tsquery` ANDs every word. For a question that is a sentence
    that meant nothing was ever found: "What is the status of invoice
    INV-2026-0042?" requires a chunk to contain "what", "is", "the" ... as
    well as the number, so the very case full text is here for -- a number
    cosine cannot find -- only worked when the number was typed alone. A
    short question stays as written; a longer one is searched for its exact
    terms (and quoted phrases), any of them."""
    terms = _TERM.findall(question)
    if len(terms) <= KEYWORD_QUERY_MAX_WORDS:
        return question
    wanted: list[str] = []
    for term in terms:
        if term.startswith('"'):
            wanted.append(term)
            continue
        word = term.strip(_EDGE_PUNCTUATION)
        if word and _is_exact_term(word) and word not in wanted:
            wanted.append(word)
    return " or ".join(wanted)


@dataclass
class _Hit:
    """Unified candidate for budget trim + render (internal or remote)."""

    kb_id: uuid.UUID
    content: str
    source_uri: str
    classification: str
    score: float
    local_only: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    #: The `kb_chunk` row of an internal hit; None for a remote one.
    chunk_id: uuid.UUID | None = None
    #: The source the chunk came from; None for an upload or a remote hit.
    data_source_id: uuid.UUID | None = None
    #: Set by `fuse_rrf`; what the budget trim ranks by. `score` stays cosine.
    rank_score: float = 0.0


def _identity(hit: _Hit) -> tuple[Any, ...]:
    if hit.chunk_id is not None:
        return ("chunk", hit.chunk_id)
    digest = hashlib.sha1(hit.content.encode(), usedforsecurity=False).hexdigest()
    return ("remote", hit.kb_id, hit.source_uri, digest)


def fuse_rrf(ranked_lists: list[list[_Hit]], *, k: int = RRF_K) -> list[_Hit]:
    """Reciprocal rank fusion: each hit scores the sum of 1 / (k + rank) over
    the lists it appears in (rank from 1), and comes back once, highest first,
    with `rank_score` set. A hit is its chunk for an internal base, and its
    base, source and text for a remote one. Ties keep first-seen order, so
    callers pass each base's vector list before its full-text list and a tie
    goes to the better vector rank."""
    fused: dict[tuple[Any, ...], _Hit] = {}
    for ranked in ranked_lists:
        for rank, hit in enumerate(ranked, start=1):
            key = _identity(hit)
            kept = fused.setdefault(key, hit)
            if kept is hit:
                hit.rank_score = 0.0
            kept.rank_score += 1.0 / (k + rank)
    return sorted(fused.values(), key=lambda h: h.rank_score, reverse=True)


async def _own_kb_ids(db: AsyncSession, *, agent: m.Agent) -> set[uuid.UUID]:
    result = await db.execute(
        select(m.KnowledgeGrant.kb_id).where(
            m.KnowledgeGrant.grantee_id.in_([agent.id, agent.department_id])
        )
    )
    return set(result.scalars().all())


#: kb id -> the departments lending it to a personal agent (`lending_departments`).
Lenders = dict[uuid.UUID, list[m.Department]]
#: The role claim the run carries for this owner, or None (`lending_departments`).
OwnerClaim = Callable[[m.OrgMember], Awaitable[str | None]]


async def lending_departments(
    db: AsyncSession, *, agent: m.Agent, owner_claim: OwnerClaim | None = None
) -> Lenders:
    """Spec A5 / ruling R3: for an agent of a personal department, each
    knowledge base granted to a department where its owner holds a real seat
    (`member_departments(seats_only=True)`: live, standard, a live seat row --
    `all_departments` is no seat), mapped to every such department -- provided
    the owner's authority holds `knowledge:view`. Empty for every other agent
    and for a departed owner (fails closed).

    The owner's authority (ruling U4): the assigned role; else the run's claim
    for the owner, asked of `owner_claim` (which answers only with the
    OWNER's claim) only then; else the role of the owner's last token
    (`last_token_role`); else nothing. The owner is looked up once: an agent
    with no live owner costs one query and never asks `owner_claim`.

    Read on every call, never cached: a seat or a role taken away takes the
    bases with it on the agent's next lookup."""
    owner_id = await live_department_owner(db, agent.id)
    if owner_id is None:
        return {}
    owner = await db.get(m.OrgMember, owner_id, populate_existing=True)
    if owner is None or owner.deleted_at is not None:
        return {}
    claim = None
    if owner.role_id is None and owner_claim is not None:
        claim = await owner_claim(owner)
    authority = await authority_for_member(db, owner, token_role=claim or owner.last_token_role)
    if perm(KNOWLEDGE, VIEW) not in authority.tenant_wide:
        return {}
    departments = await member_departments(db, member=owner, seats_only=True)
    if not departments:
        return {}
    by_id = {d.id: d for d in departments}
    rows = (
        await db.execute(
            select(m.KnowledgeGrant.kb_id, m.KnowledgeGrant.grantee_id).where(
                m.KnowledgeGrant.tenant_id == agent.tenant_id,
                m.KnowledgeGrant.grantee_id.in_(by_id),
            )
        )
    ).all()
    lenders: Lenders = {}
    for kb_id, grantee_id in rows:
        lenders.setdefault(kb_id, []).append(by_id[grantee_id])
    return lenders


async def borrowed_kb_sources(
    db: AsyncSession, *, agent: m.Agent, owner_claim: OwnerClaim | None = None
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Each knowledge base a personal agent borrows from its owner's
    departments, mapped to the departments lending it (spec A5)."""
    lenders = await lending_departments(db, agent=agent, owner_claim=owner_claim)
    return {kb_id: {d.id for d in depts} for kb_id, depts in lenders.items()}


async def granted_kb_ids(
    db: AsyncSession,
    *,
    agent: m.Agent,
    owner_claim: OwnerClaim | None = None,
    lenders: Lenders | None = None,
) -> set[uuid.UUID]:
    """The agent's own grants (to it and to its department) and, for a
    personal agent, the bases it borrows. `lenders` is an already resolved
    `lending_departments` for this run, so a caller asking twice resolves once."""
    if lenders is None:
        lenders = await lending_departments(db, agent=agent, owner_claim=owner_claim)
    return await _own_kb_ids(db, agent=agent) | set(lenders)


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


def _trim_hits_to_budget(hits: list[_Hit], token_budget: int) -> list[_Hit]:
    scored = sorted(hits, key=lambda h: h.rank_score, reverse=True)
    out: list[_Hit] = []
    used = 0
    for h in scored:
        cost = _estimate_tokens(h.content)
        if used + cost > token_budget:
            continue
        out.append(h)
        used += cost
    return out


async def _embed_for_kb(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb: m.KnowledgeBase,
    query_text: str,
    local_agent: bool,
    restricted_run: bool = False,
    skipped_local: list[str] | None = None,
    embedded: dict[tuple[str, str | None], list[float]] | None = None,
) -> list[float] | None:
    """Query embedding with the KB's own model, through the tenant's own
    provider credentials. Skip this KB on failure -- at WARNING with the
    reason, because a base that silently returns nothing is otherwise
    indistinguishable from one that has no relevant content.

    The query stays local when the base must (restricted, local-only) and
    when the agent runs on a local model: such an agent may hold restricted
    material, and the question it searches with is derived from it -- the
    same rule memory embeddings follow. So it does for a run that holds
    restricted content, whatever its model (`restricted_run`).

    `embedded` is one search's vectors so far: bases that share a model and
    the same locality rule share the vector, instead of each asking the
    provider for it again."""
    require_local = (
        require_local_reason(kb=kb)
        or (LOCAL_AGENT_REASON if local_agent else None)
        or (RESTRICTED_RUN_REASON if restricted_run else None)
    )
    shared = (kb.embedding_model, require_local)
    if embedded is not None and shared in embedded:
        return embedded[shared]
    try:
        vector = await get_model_router().embed(
            query_text,
            model=kb.embedding_model,
            tenant_id=tenant_id,
            db=db,
            require_local=require_local,
        )
        if embedded is not None:
            embedded[shared] = vector
        return vector
    except EmbeddingUnavailable as exc:
        # A base whose cloud embedding the question may not reach: the caller
        # tells the member, who otherwise sees the base as merely empty.
        if isinstance(exc, EmbeddingMustStayLocal) and skipped_local is not None:
            skipped_local.append(kb.name)
        logger.warning(
            "embedding unavailable for kb %s model %s, skipping: %s",
            kb.id,
            kb.embedding_model,
            exc,
        )
        return None
    except Exception:
        logger.exception("embed failed for kb %s — skipping", kb.id)
        return None


async def _widen_hnsw_scan(db: AsyncSession) -> None:
    """Let an HNSW scan return enough rows for the filtered candidate list,
    for the rest of this transaction: `hnsw.ef_search`, and
    `hnsw.iterative_scan = relaxed_order`, which keeps scanning until the
    filtered LIMIT is met (the order may be slightly off; fusion re-sorts
    anyway). Lasting to the end of the transaction is harmless: it only
    widens a later HNSW scan of `kb_chunk` in the same transaction the same
    way, and no other table has an HNSW index.

    Only from pgvector 0.8.0, the version migration 0143 builds the index
    from: below it there is no index to widen. And pgvector reserves the
    `hnsw.` prefix, so setting a name an older version does not know is an
    error that would abort the transaction."""
    global _pgvector_version
    if _pgvector_version is None:
        extversion = (
            await db.execute(text("SELECT extversion FROM pg_extension WHERE extname = 'vector'"))
        ).scalar_one_or_none()
        _pgvector_version = (
            tuple(int(p) for p in extversion.split(".")[:2] if p.isdigit()) if extversion else ()
        )
    if _pgvector_version < (0, 8):
        return
    await db.execute(
        text(
            "SELECT set_config('hnsw.ef_search', :ef, true), "
            "set_config('hnsw.iterative_scan', 'relaxed_order', true)"
        ),
        {"ef": str(HNSW_EF_SEARCH)},
    )


async def _nearest_chunks(
    db: AsyncSession,
    *,
    kb_id: uuid.UUID,
    stmt: Select[tuple[m.KbChunk]],
    query_embedding: list[float],
    whole_base: bool,
) -> list[m.KbChunk]:
    """The base's `_CANDIDATE_LIMIT` chunks nearest the question.

    Through the HNSW index when the base is large enough to gain from it
    (`INDEX_MIN_CHUNKS`); as the planner sees fit otherwise, and again
    whenever the index hands back fewer candidates than asked for -- so a
    search never finds less than it did before. `whole_base` is False for a
    search narrowed to a few documents, which the index cannot serve."""
    by_vector = stmt.order_by(m.KbChunk.embedding.cosine_distance(query_embedding)).limit(
        _CANDIDATE_LIMIT
    )
    if (
        whole_base
        and (_pgvector_version or ()) >= (0, 8)
        and _index_skipped_until.get(kb_id, 0.0) <= time.monotonic()
    ):
        probe = stmt.with_only_columns(m.KbChunk.id).limit(INDEX_MIN_CHUNKS).subquery()
        if (await db.scalar(select(func.count()).select_from(probe))) >= INDEX_MIN_CHUNKS:
            # For this statement only: without a sort to fall back on, the
            # planner orders by the index. Set back at once, the transaction
            # is the caller's. A statement that fails aborts it anyway.
            await db.execute(text("SELECT set_config('enable_sort', 'off', true)"))
            chunks = list((await db.execute(by_vector)).scalars().all())
            await db.execute(text("SELECT set_config('enable_sort', 'on', true)"))
            if len(chunks) >= _CANDIDATE_LIMIT:
                return chunks
            _index_skipped_until[kb_id] = time.monotonic() + _INDEX_RETRY_SECONDS
    return list((await db.execute(by_vector)).scalars().all())


@dataclass(frozen=True)
class _AccessScope:
    """One search's source-access filter (`DataSource.follow_source_access`).

    `following` is every source of the tenant that follows access -- deleted
    ones too, so their leftover chunks stay hidden. `visible` holds the
    viewer's principals for each following source present in the searched
    bases, resolved once per search: sources may sit in different
    directories, so the principals are per source."""

    following: frozenset[uuid.UUID]
    visible: Mapping[uuid.UUID, frozenset[str]]

    def condition(self) -> ColumnElement[bool]:
        """A chunk is shown when it has no source, its source does not follow
        access, or the base's complete access row for its document shares a
        principal the viewer holds for that source. No row, an incomplete
        row, or no principal in common: hidden."""
        access = m.KbDocumentAccess
        branches = [
            and_(access.data_source_id == ds_id, access.principals.overlap(sorted(principals)))
            for ds_id, principals in sorted(self.visible.items())
            if principals
        ]
        granted = (
            exists().where(
                access.tenant_id == m.KbChunk.tenant_id,
                access.kb_id == m.KbChunk.kb_id,
                access.data_source_id == m.KbChunk.data_source_id,
                access.source_uri == m.KbChunk.source_uri,
                access.complete.is_(True),
                or_(*branches),
            )
            if branches
            else false()
        )
        return or_(
            m.KbChunk.data_source_id.is_(None),
            m.KbChunk.data_source_id.not_in(sorted(self.following)),
            granted,
        )


async def _access_scope(
    db: AsyncSession, *, tenant_id: uuid.UUID, kb_ids: set[uuid.UUID], viewer: Viewer
) -> _AccessScope | None:
    """The filter for a search of `kb_ids` by `viewer`; None when no source
    of the tenant follows access, so the search is as it always was."""
    sources = list(
        (
            await db.execute(
                select(m.DataSource).where(
                    m.DataSource.tenant_id == tenant_id,
                    m.DataSource.follow_source_access.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    if not sources:
        return None
    following = frozenset(ds.id for ds in sources)
    # Only a source with a complete row in these bases can show anything, so
    # only those are asked who the viewer is.
    present = set(
        (
            await db.execute(
                select(m.KbDocumentAccess.data_source_id)
                .where(
                    m.KbDocumentAccess.tenant_id == tenant_id,
                    m.KbDocumentAccess.kb_id.in_(sorted(kb_ids)),
                    m.KbDocumentAccess.data_source_id.in_(sorted(following)),
                    m.KbDocumentAccess.complete.is_(True),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    visible = await principals_by_source(
        db,
        viewer=viewer,
        data_sources=[ds for ds in sources if ds.id in present and ds.deleted_at is None],
    )
    return _AccessScope(following=following, visible=visible)


async def source_access_condition(
    db: AsyncSession, *, tenant_id: uuid.UUID, kb_ids: set[uuid.UUID], viewer: Viewer
) -> ColumnElement[bool] | None:
    """What `viewer` may open of `kb_ids`, as a condition on `KbChunk`; None
    when nothing is filtered. The one filter every reader of chunk text uses
    (search, similar chunks, the admin chunk list)."""
    scope = await _access_scope(db, tenant_id=tenant_id, kb_ids=kb_ids, viewer=viewer)
    return scope.condition() if scope is not None else None


async def _bases_holding_following_sources(
    db: AsyncSession, *, tenant_id: uuid.UUID, kb_ids: list[uuid.UUID], scope: _AccessScope
) -> set[uuid.UUID]:
    """Which of `kb_ids` hold anything of a source that follows access: an
    access row or a live chunk of one."""
    following = sorted(scope.following)
    rows = await db.execute(
        select(m.KbDocumentAccess.kb_id)
        .where(
            m.KbDocumentAccess.tenant_id == tenant_id,
            m.KbDocumentAccess.kb_id.in_(kb_ids),
            m.KbDocumentAccess.data_source_id.in_(following),
        )
        .union(
            live_chunks()
            .with_only_columns(m.KbChunk.kb_id)
            .where(
                m.KbChunk.tenant_id == tenant_id,
                m.KbChunk.kb_id.in_(kb_ids),
                m.KbChunk.data_source_id.in_(following),
            )
        )
    )
    return set(rows.scalars().all())


async def _search_internal(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb: m.KnowledgeBase,
    query_embedding: list[float] | None,
    query_text: str,
    only_sources: Mapping[str, str] | None = None,
    access: ColumnElement[bool] | None = None,
) -> tuple[list[_Hit], list[_Hit]]:
    """(top by cosine, top by full text), each at most `_CANDIDATE_LIMIT` and
    under the same filters. The full-text list is empty for a question with
    no words in it (`#`, `--`, blank), the first one without a
    `query_embedding`.

    `access` is the viewer's source-access filter (`_AccessScope`). In the
    query, so the candidate limit counts only what the viewer may see."""
    stmt = live_chunks().where(m.KbChunk.tenant_id == tenant_id, m.KbChunk.kb_id == kb.id)
    if access is not None:
        stmt = stmt.where(access)
    if only_sources is not None:
        # In the query, so other documents cannot crowd these out of the
        # candidate limit.
        stmt = stmt.where(m.KbChunk.source_uri.in_(sorted(only_sources)))
    vector_chunks: list[m.KbChunk] = []
    if query_embedding is not None:
        await _widen_hnsw_scan(db)
        vector_chunks = await _nearest_chunks(
            db,
            kb_id=kb.id,
            stmt=stmt,
            query_embedding=query_embedding,
            whole_base=only_sources is None,
        )
    text_chunks: list[m.KbChunk] = []
    searched = full_text_query(query_text)
    if _HAS_WORD.search(searched):
        tsq = func.websearch_to_tsquery("simple", searched)
        # `numnode` is 0 for a query without lexemes; the planner folds the
        # constant, so such a query reads no rows at all.
        by_text = (
            stmt.where(func.numnode(tsq) > 0, m.KbChunk.search_tsv.bool_op("@@")(tsq))
            .order_by(func.ts_rank_cd(m.KbChunk.search_tsv, tsq).desc(), m.KbChunk.id)
            .limit(_CANDIDATE_LIMIT)
        )
        text_chunks = list((await db.execute(by_text)).scalars().all())
    # A chunk's own label may be looser than its source's or its base's: chunks
    # stored before ingest copied those labels read `internal`, and a label
    # changed later on the base or source is not rewritten into every chunk.
    # Judge each hit by the strictest of the three.
    source_ids = {
        c.data_source_id for c in (*vector_chunks, *text_chunks) if c.data_source_id is not None
    }
    source_labels: dict[uuid.UUID, str] = {}
    if source_ids:
        source_labels = {
            row.id: row.classification
            for row in (
                await db.execute(
                    select(m.DataSource.id, m.DataSource.classification).where(
                        m.DataSource.tenant_id == tenant_id, m.DataSource.id.in_(source_ids)
                    )
                )
            ).all()
        }

    def to_hit(c: m.KbChunk) -> _Hit:
        score = 0.0
        if c.embedding is not None and query_embedding is not None:
            score = cosine_similarity(c.embedding, query_embedding)
        return _Hit(
            kb_id=kb.id,
            content=c.content,
            source_uri=c.source_uri,
            classification=strictest(
                c.classification,
                kb.classification,
                source_labels.get(c.data_source_id) if c.data_source_id else None,
            ),
            score=score,
            local_only=kb.local_only,
            chunk_id=c.id,
            data_source_id=c.data_source_id,
        )

    return [to_hit(c) for c in vector_chunks], [to_hit(c) for c in text_chunks]


async def _search_external(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb: m.KnowledgeBase,
    query_embedding: list[float],
    query_text: str,
) -> list[_Hit]:
    if kb.credential_id is None:
        logger.info("external kb %s has no credential_id — skipping", kb.id)
        return []
    try:
        index = await resolve_vector_index(db, tenant_id=tenant_id, type_id=kb.index_type)
        auth = SourceAuthContext(db, tenant_id=tenant_id)
        remote = await index.search(
            kb.index_config or {},
            auth,
            credential_id=str(kb.credential_id),
            query_embedding=query_embedding,
            query_text=query_text,
            limit=_CANDIDATE_LIMIT,
        )
    except VectorIndexError:
        logger.info("vector index search failed for kb %s — skipping", kb.id, exc_info=True)
        return []
    except Exception:
        logger.exception("vector index search errored for kb %s — skipping", kb.id)
        return []

    hits: list[_Hit] = []
    for r in remote:
        # The index may label its own hits, but never more loosely than the base.
        classification = strictest(r.classification, kb.classification)
        hits.append(
            _Hit(
                kb_id=kb.id,
                content=r.content,
                source_uri=r.source_uri or f"index://{kb.id}",
                classification=classification,
                score=r.score,
                local_only=kb.local_only,
                metadata=dict(r.metadata),
            )
        )
    return hits


async def retrieve_kb_context(
    db: AsyncSession,
    *,
    agent: m.Agent,
    tenant_id: uuid.UUID,
    query_text: str,
    frame: dict[str, Any] | None = None,
    model_locality: str = "cloud",
    token_budget: int = KB_TOKEN_BUDGET,
    only_kb_ids: frozenset[uuid.UUID] | None = None,
    released_kb_ids: frozenset[uuid.UUID] | None = None,
    skipped_local: list[str] | None = None,
    only_sources: Mapping[str, str] | None = None,
    owner_claim: OwnerClaim | None = None,
    lenders: Lenders | None = None,
    viewer: Viewer | None = None,
    run: m.AgentRun | None = None,
    restricted: bool = False,
) -> tuple[str, bool]:
    """Returns (context, contains_restricted). `contains_restricted` is true
    when any returned text is restricted or from a local-only base: text that
    may only reach a local model. frame/model_locality default
    to the safe/conservative values (no cleared_classes override, cloud
    locality) so existing callers that don't pass them get the strictest
    behavior — run_agent (the only production caller) always passes both
    explicitly.

    `only_kb_ids` is what the operator attached to THIS turn with `#`
    (`chat/service.py`). It is INTERSECTED with the agent's grants, never
    substituted for them: a reference to a knowledge base this agent may not
    read narrows the search to nothing and returns "", rather than reading it
    or quietly falling back to everything. Same monotonic "can only tighten"
    rule the frame algebra uses -- None means no narrowing at all, which is
    every pre-existing caller.

    `released_kb_ids` are the bases the member pinned to the chat or its
    project (oc8 Chat §5.5, `chat.context.manifest`): THEIR release, made under
    their own `knowledge:view`, so these are searched whether or not the agent
    holds a grant, IN ADDITION to the agent's own grants (narrowed by
    `only_kb_ids` when given). The caller re-checks the member's right to
    each one first. Classification and the model's locality still filter
    every hit below.

    `skipped_local`, when given, receives the name of every base that was not
    searched because the question must stay local and the base embeds with a
    cloud model or is an external index, or in which a search by words alone
    found nothing.

    A chat's own base (`kind='chat'`, spec §5.4) is searched ONLY when the
    caller names it in `only_kb_ids` (`search_chat_files`). Not through a
    grant, not through `released_kb_ids` alone: nothing that feeds those sets
    for an agent's normal search may ever reach a chat's files, so even a
    stray grant or pin on one is ignored here.

    `only_sources`, when given, maps the `source_uri`s that may be returned
    to the name each is shown under: every other document is left out, and a
    hit's source is shown by that name (`search_chat_files`: the files on
    the branch a run answers, named by the file the model can read).

    `owner_claim` and `lenders` are `lending_departments`' input and answer:
    how to read the owner's claim on this run, or the lenders the caller
    already resolved for this run.

    `viewer` is the person the answer goes back to (`viewer_for_run`). A
    source that follows access shows only the documents that person may read
    there; None is nobody in particular, who sees only what the whole
    organisation may -- never "unfiltered". A remote index cannot filter by
    access, so an external base holding such a source is not searched. For a
    person, the top hits of such a source are then confirmed with the source
    itself (`live_check`): a document the source does not confirm is
    dropped, and when that was for want of an answer rather than a revoke the
    context ends with `UNCONFIRMED_NOTE`.

    `run` is the run that asks: one that holds restricted content has its question
    embedded on a local model only, searches a base with a cloud model by words, and
    no external index (`restricted`: the caller knows of such content before the run
    is marked). It is also the run that is told the text: the strictest class of what it gets
    is kept on it (`data_rights.touched.note_knowledge`), and with it on
    whatever quotes the run."""
    own_kb_ids = await _own_kb_ids(db, agent=agent)
    if lenders is None:
        lenders = await lending_departments(db, agent=agent, owner_claim=owner_claim)
    kb_ids = own_kb_ids | set(lenders)
    # A base the agent holds itself, or the member released, is judged by the
    # agent's frame alone; only a base it merely borrows must also be cleared
    # by the frame of a department lending it (ruling R3).
    borrowed_only = {
        kb_id: depts
        for kb_id, depts in lenders.items()
        if kb_id not in own_kb_ids and kb_id not in (released_kb_ids or ())
    }
    if only_kb_ids is not None:
        # Intersection, never replacement. A `#` reference cannot reach a base
        # the agent has no grant to.
        kb_ids = {kb_id for kb_id in kb_ids if kb_id in only_kb_ids}
    if released_kb_ids:
        # In addition to the grants (Ruling 34): pinning never makes the agent
        # know less. Only a `#` on the message narrows, and only the grants.
        kb_ids = set(kb_ids) | set(released_kb_ids)
    if not kb_ids:
        return "", False

    bases = list(
        (
            await db.execute(
                select(m.KnowledgeBase).where(
                    m.KnowledgeBase.tenant_id == tenant_id,
                    m.KnowledgeBase.id.in_(kb_ids),
                    m.KnowledgeBase.deleted_at.is_(None),
                    or_(
                        m.KnowledgeBase.kind == KB_KIND_SHARED,
                        m.KnowledgeBase.id.in_(sorted(only_kb_ids or ())),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    if not bases:
        return "", False

    scope = await _access_scope(
        db,
        tenant_id=tenant_id,
        kb_ids={kb.id for kb in bases},
        viewer=viewer or TENANT_ONLY,
    )
    access = scope.condition() if scope is not None else None
    unfilterable: set[uuid.UUID] = set()
    external = [
        kb.id for kb in bases if (kb.index_type or INTERNAL_INDEX_TYPE) != INTERNAL_INDEX_TYPE
    ]
    if scope is not None and external:
        unfilterable = await _bases_holding_following_sources(
            db, tenant_id=tenant_id, kb_ids=external, scope=scope
        )

    local_agent = await agent_runs_locally(db, agent, model_locality)
    restricted_run = restricted or await holds_restricted(db, run)
    # Each internal base's vector list, then its full-text list; each external
    # base's one remote list. Fused once, across bases, before any filter.
    ranked_lists: list[list[_Hit]] = []
    embedded: dict[tuple[str, str | None], list[float]] = {}
    for kb in bases:
        if kb.id in unfilterable:
            logger.warning(
                "external kb %s holds a source that follows access -- not searched", kb.id
            )
            continue
        index_type = kb.index_type or INTERNAL_INDEX_TYPE
        if restricted_run and index_type != INTERNAL_INDEX_TYPE:
            # Somebody else's index gets neither the words nor the vector.
            if skipped_local is not None:
                skipped_local.append(kb.name)
            continue
        # A restricted run finds a cloud-embedded base by its words, which stay here.
        kept_here: list[str] = []
        query_embedding = await _embed_for_kb(
            db,
            tenant_id=tenant_id,
            kb=kb,
            query_text=query_text,
            local_agent=local_agent,
            restricted_run=restricted_run,
            skipped_local=kept_here,
            embedded=embedded,
        )
        if query_embedding is None and not (restricted_run and kept_here):
            if skipped_local is not None:
                skipped_local.extend(kept_here)
            continue
        if index_type == INTERNAL_INDEX_TYPE:
            found = await _search_internal(
                db,
                tenant_id=tenant_id,
                kb=kb,
                query_embedding=query_embedding,
                query_text=query_text,
                only_sources=only_sources,
                access=access,
            )
            ranked_lists.extend(found)
            if query_embedding is None and skipped_local is not None and not any(found):
                # Words alone find less: nothing found does not say that there is nothing.
                skipped_local.extend(kept_here)
        elif query_embedding is not None:
            ranked_lists.append(
                await _search_external(
                    db,
                    tenant_id=tenant_id,
                    kb=kb,
                    query_embedding=query_embedding,
                    query_text=query_text,
                )
            )

    all_hits = fuse_rrf(ranked_lists)
    if only_sources is not None:
        all_hits = [h for h in all_hits if h.source_uri in only_sources]
    if not all_hits:
        return "", False

    cleared = effective_cleared_classes(frame or {})
    # The owner reads a base through each department lending it, so what any
    # one of them clears is cleared -- never beyond the agent's own frame
    # (ruling T6-3).
    cleared_by_kb = {
        kb_id: cleared
        & frozenset().union(*(effective_cleared_classes(d.frame or {}) for d in depts))
        for kb_id, depts in borrowed_only.items()
    }
    # A local-only base's text reaches a local model only, like restricted text.
    cleared_hits = [
        h
        for h in all_hits
        if classification_rule(
            h.classification, cleared_by_kb.get(h.kb_id, cleared), model_locality
        ).effect
        is Effect.ALLOW
        and (not h.local_only or model_locality == "local")
    ]
    if not cleared_hits:
        return "", False

    selected = _trim_hits_to_budget(cleared_hits, token_budget)
    live = NOTHING_DROPPED
    if selected and scope is not None and viewer is not None:
        # The stored lists lag a revoke by up to one sweep: the source is
        # asked again about the top documents, and may only take hits away.
        live = await live_check(
            db,
            tenant_id=tenant_id,
            viewer=viewer,
            documents=[(h.data_source_id, h.source_uri) for h in selected],
        )
        selected = [h for h in selected if (h.data_source_id, h.source_uri) not in live.dropped]
    note = UNCONFIRMED_NOTE if live.unconfirmed else ""
    if not selected:
        return note, False

    # Marks the run: the router then refuses a cloud model for it (and for any
    # fallback), and the department cache skips it.
    contains_restricted = any(h.classification == "restricted" or h.local_only for h in selected)

    if run is not None:
        from oc8.data_rights.touched import note_knowledge

        labels = [h.classification for h in selected]
        await note_knowledge(db, run, *labels, "restricted" if contains_restricted else None)

    by_kb: dict[uuid.UUID, list[_Hit]] = {}
    for h in selected:
        by_kb.setdefault(h.kb_id, []).append(h)

    sections: list[str] = []
    for kb_id, kb_hits in by_kb.items():
        kb = next((b for b in bases if b.id == kb_id), None)
        kb_name = kb.name if kb is not None else str(kb_id)
        body = "\n".join(
            f"- {h.content} (source: {(only_sources or {}).get(h.source_uri, h.source_uri)})"
            for h in kb_hits
        )
        sections.append(f"[Knowledge: {kb_name}]\n{body}")

    if note:
        sections.append(note)
    return "\n\n".join(sections), contains_restricted


@dataclass(frozen=True)
class SimilarChunkRow:
    """A plain, non-ORM view of one chunk nearest to a query chunk -- the
    read-path guard forbids `KbChunk` itself from leaving this module (or the
    other allowlisted modules), so this is what the API layer and
    serializers work with instead."""

    id: uuid.UUID
    kb_id: uuid.UUID
    source_uri: str
    content: str
    classification: str
    chunk_metadata: dict[str, Any]
    created_at: dt.datetime
    similarity: float
    data_source_id: uuid.UUID | None = None


async def similar_chunks(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    kb_id: uuid.UUID,
    chunk_id: uuid.UUID,
    limit: int = SIMILAR_CHUNKS_LIMIT,
    viewer: Viewer | None = None,
) -> list[SimilarChunkRow] | None:
    """Top-`limit` live chunks in the same KB nearest to `chunk_id` by cosine
    similarity, excluding `chunk_id` itself. Returns `None` if `chunk_id`
    doesn't exist, isn't live, isn't in `kb_id`, has no embedding yet, or is
    hidden from `viewer` -- the caller turns that into a 404.

    Chunks of a source that follows access are filtered by `viewer` the way
    `retrieve_kb_context` filters them, the live check included; None is
    nobody in particular."""
    scope = await _access_scope(
        db, tenant_id=tenant_id, kb_ids={kb_id}, viewer=viewer or TENANT_ONLY
    )
    base = live_chunks()
    if scope is not None:
        base = base.where(scope.condition())
    source = (
        await db.execute(
            base.where(
                m.KbChunk.tenant_id == tenant_id,
                m.KbChunk.kb_id == kb_id,
                m.KbChunk.id == chunk_id,
            )
        )
    ).scalar_one_or_none()
    if source is None or source.embedding is None:
        return None
    # The same HNSW post-filter cap as `_search_internal`: other bases' rows
    # would otherwise crowd this base's neighbours out of the scan.
    await _widen_hnsw_scan(db)
    stmt = (
        base.where(
            m.KbChunk.tenant_id == tenant_id,
            m.KbChunk.kb_id == kb_id,
            m.KbChunk.id != chunk_id,
            m.KbChunk.embedding.is_not(None),
        )
        .order_by(m.KbChunk.embedding.cosine_distance(source.embedding))
        .limit(limit)
    )
    rows = (await db.execute(stmt)).scalars().all()
    result = []
    for c in rows:
        assert c.embedding is not None  # narrowed by the `is_not(None)` predicate above
        result.append(
            SimilarChunkRow(
                id=c.id,
                kb_id=c.kb_id,
                source_uri=c.source_uri,
                content=c.content,
                classification=c.classification,
                chunk_metadata=c.chunk_metadata,
                created_at=c.created_at,
                similarity=cosine_similarity(source.embedding, c.embedding),
                data_source_id=c.data_source_id,
            )
        )
    if scope is not None and viewer is not None:
        dropped = (
            await live_check(
                db,
                tenant_id=tenant_id,
                viewer=viewer,
                documents=[
                    (source.data_source_id, source.source_uri),
                    *((r.data_source_id, r.source_uri) for r in result),
                ],
            )
        ).dropped
        if (source.data_source_id, source.source_uri) in dropped:
            return None
        result = [r for r in result if (r.data_source_id, r.source_uri) not in dropped]
    return result
