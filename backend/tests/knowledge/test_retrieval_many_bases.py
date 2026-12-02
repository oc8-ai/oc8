"""An agent with several knowledge bases: what one search costs.

Each base used to ask the embedding provider for the same vector again, and a
base of a few thousand chunks was read whole and sorted although the vector
index would have answered it. Neither may change what a search finds.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from oc8 import models as m
from oc8.knowledge import retrieval
from oc8.knowledge.retrieval import retrieve_kb_context
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

QUERY = "what does the handbook say about overtime"


def _vec(seed: int) -> list[float]:
    return [float((seed + i) % 23) for i in range(EMBED_DIM)]


class _CountingRouter:
    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str | None]] = []

    async def embed(
        self,
        text: str,
        model: str | None = None,
        *,
        require_local: str | None = None,
        **_: object,
    ) -> list[float]:
        self.calls.append((model, require_local))
        return _vec(7)


async def _agent_with_bases(
    db: Any, tenant: uuid.UUID, bases: list[dict[str, Any]], chunks: int = 3
) -> tuple[m.Agent, list[m.KnowledgeBase]]:
    agent = m.Agent(tenant_id=tenant, department_id=uuid.uuid4(), name="A")
    db.add(agent)
    await db.flush()
    made = []
    for n, fields in enumerate(bases):
        kb = m.KnowledgeBase(tenant_id=tenant, name=f"Base {n}", **fields)
        db.add(kb)
        await db.flush()
        db.add(
            m.KnowledgeGrant(
                tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
            )
        )
        for i in range(chunks):
            db.add(
                m.KbChunk(
                    tenant_id=tenant,
                    kb_id=kb.id,
                    content=f"base {n} paragraph {i}",
                    embedding=_vec(7 + i),
                    source_uri=f"upload://{n}/{i}.txt",
                    chunk_metadata={"chunk_index": 0},
                )
            )
        made.append(kb)
    await db.flush()
    return agent, made


async def test_bases_sharing_a_model_share_the_question_s_vector(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    router = _CountingRouter()
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: router)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _ = await _agent_with_bases(
            db, tenant, [{"embedding_model": "nomic-embed-text"}] * 4
        )
        ctx, _ = await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=QUERY, frame={}, model_locality="cloud"
        )
    assert len(router.calls) == 1
    for n in range(4):
        assert f"base {n} paragraph" in ctx


async def test_a_base_that_must_stay_local_is_not_served_a_vector_asked_for_without_that_rule(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same model, different rule: the refusal of a cloud provider is decided
    per call, so the local-only base asks for itself."""
    router = _CountingRouter()
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: router)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _ = await _agent_with_bases(
            db,
            tenant,
            [
                {"embedding_model": "openai/text-embedding-3-small"},
                {"embedding_model": "openai/text-embedding-3-small", "local_only": True},
                {"embedding_model": "nomic-embed-text"},
            ],
        )
        await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=QUERY, frame={}, model_locality="local"
        )
    assert len(router.calls) == 3
    assert len({rule for model, rule in router.calls if model and model.startswith("openai/")}) == 2


async def test_a_large_base_is_searched_through_the_index_and_finds_its_nearest_chunks(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _CountingRouter())
    monkeypatch.setattr(retrieval, "INDEX_MIN_CHUNKS", 4)
    monkeypatch.setattr(retrieval, "_CANDIDATE_LIMIT", 3)
    monkeypatch.setattr(retrieval, "_index_skipped_until", {})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, (kb,) = await _agent_with_bases(
            db, tenant, [{"embedding_model": "nomic-embed-text"}], chunks=6
        )
        ctx, _ = await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=QUERY, frame={}, model_locality="cloud"
        )
        # The planner switch was for the one statement, not the caller's transaction.
        assert (await db.execute(text("SHOW enable_sort"))).scalar_one() == "on"
    assert kb.id not in retrieval._index_skipped_until
    # Paragraph 0 carries the question's own vector.
    assert "base 0 paragraph 0" in ctx


async def test_a_base_the_index_finds_too_little_of_is_read_whole_and_left_off_the_index(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fewer candidates than asked for means the index is the wrong tool for
    this base (too thin a share of it, or chunks without a vector): the search
    still returns everything the base has, and stops trying for a while."""
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _CountingRouter())
    monkeypatch.setattr(retrieval, "INDEX_MIN_CHUNKS", 4)
    monkeypatch.setattr(retrieval, "_index_skipped_until", {})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, (kb,) = await _agent_with_bases(
            db, tenant, [{"embedding_model": "nomic-embed-text"}], chunks=6
        )
        ctx, _ = await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=QUERY, frame={}, model_locality="cloud"
        )
    for i in range(6):
        assert f"base 0 paragraph {i}" in ctx
    assert kb.id in retrieval._index_skipped_until


async def test_a_small_base_is_never_sent_to_the_index(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _CountingRouter())
    monkeypatch.setattr(retrieval, "_index_skipped_until", {})
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, (kb,) = await _agent_with_bases(
            db, tenant, [{"embedding_model": "nomic-embed-text"}], chunks=6
        )
        ctx, _ = await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=QUERY, frame={}, model_locality="cloud"
        )
    assert "base 0 paragraph 0" in ctx
    # Below INDEX_MIN_CHUNKS no attempt was made, so none was recorded as failed.
    assert kb.id not in retrieval._index_skipped_until
