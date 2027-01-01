"""What a run with restricted content searches with reaches a local embedding model only,
whichever model the run itself talks to."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select, text

from oc8 import models as m
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.config import get_settings
from oc8.copilot.agent_match import clear_embedding_cache, rank_texts
from oc8.data_rights.asker import AUTOMATIC
from oc8.knowledge.retrieval import retrieve_kb_context
from oc8.learning.proposals import edit_record
from oc8.memory import router
from oc8.memory.router import LOCAL_ONLY_KEY, learned_lessons_for, retrieve_context, write_memory
from oc8.modelrouter import EmbeddingMustStayLocal, EmbeddingUnavailable
from oc8.modelrouter.router import embedding_local_tag
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

CLOUD, LOCAL = "openai_compatible/embed", "local-embed"
SECRET = "SECRET-ASK handbook"


class _Embedders:
    """Notes which model was given which text; refuses as `ModelRouter` does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, local: bool) -> None:
        self.local = local
        self.cloud: list[str] = []
        self.here: list[str] = []
        for place in ("memory.router", "knowledge.retrieval", "copilot.agent_match"):
            monkeypatch.setattr(f"oc8.{place}.get_model_router", lambda: self)
        monkeypatch.setattr(get_settings(), "default_embedding_model", CLOUD)
        monkeypatch.setattr(get_settings(), "local_embedding_model", LOCAL)
        clear_embedding_cache()

    async def cloud_embedding_refusal(
        self, model: str, *, require_local: str | None = None, **_: Any
    ) -> str | None:
        return require_local

    async def embed(
        self, text: str, model: str | None = None, *, require_local: str | None = None, **_: Any
    ) -> list[float]:
        assert model is not None
        if embedding_local_tag(model) is None:
            if require_local:
                raise EmbeddingMustStayLocal(require_local)
            self.cloud.append(text)
        elif not self.local:
            raise EmbeddingUnavailable("no local embedder")
        else:
            self.here.append(text)
        return [1.0] * EMBED_DIM

    async def embed_many(self, texts: list[str], model: str | None = None, **kw: Any) -> Any:
        kw = {"require_local": kw.get("require_local")}
        return [await self.embed(one, model, **kw) for one in texts]


async def _world(
    db: Any, tenant: uuid.UUID, *, restricted: bool
) -> tuple[m.Agent, m.AgentRun, m.KnowledgeBase]:
    """An agent on a cloud model with a base that is embedded by one, and a run of it."""
    config = m.ModelConfig(tenant_id=tenant, provider="anthropic", model="x", locality="cloud")
    db.add(config)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant, department_id=uuid.uuid4(), name="A", model_config_id=config.id
    )
    kb = m.KnowledgeBase(tenant_id=tenant, name="Handbook", embedding_model=CLOUD)
    db.add_all([agent, kb])
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        source="chat",
        state="running",
        context={"contains_restricted": True} if restricted else {},
    )
    db.add_all(
        [
            run,
            m.KnowledgeGrant(
                tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
            ),
            m.KbChunk(
                tenant_id=tenant,
                kb_id=kb.id,
                content="The handbook says hello.",
                source_uri="a.txt",
                classification="internal",
                embedding=[1.0] * EMBED_DIM,
            ),
        ]
    )
    await db.flush()
    return agent, run, kb


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("what", ["memory", "lessons", "knowledge", "templates", "preamble"])
async def test_what_a_restricted_run_searches_with_stays_here(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    restricted: bool,
    local: bool,
) -> None:
    embedders = _Embedders(monkeypatch, local=local)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _kb = await _world(db, tenant, restricted=restricted)
        common = {"agent": agent, "tenant_id": tenant, "run": run, "model_locality": "cloud"}
        if what == "memory":
            await retrieve_context(db, frame={}, query_text=SECRET, **common)
        elif what == "lessons":
            db.add(m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id))
            await db.flush()
            await learned_lessons_for(
                db, agent=agent, member_id=None, task_text=SECRET, model_locality="cloud", run=run
            )
        elif what == "knowledge":
            skipped: list[str] = []
            found, _ = await retrieve_kb_context(
                db, query_text="handbook", skipped_local=skipped, **common
            )
            # Without an embedder that may see it, by its words.
            assert "says hello" in found
            assert skipped == []
        elif what == "templates":
            ranked = await rank_texts(
                db, request=SECRET, texts=[("", "a")], copilot=agent, restricted=restricted
            )
            assert (ranked is None) is (restricted and not local)
        else:
            preamble = await build_run_preamble(
                db,
                agent=agent,
                tenant_id=tenant,
                task_text=SECRET,
                frame={},
                model_locality="cloud",
                caps=ModelCaps(),
                max_steps=5,
                run_id=run.id,
            )
            assert preamble.messages
    assert bool(embedders.cloud) is not restricted
    if what != "knowledge" and restricted:
        assert bool(embedders.here) is local


async def test_a_run_another_session_marked_counts_as_restricted(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A container's gateway marks it in a session of its own; a later search asks here."""
    embedders = _Embedders(monkeypatch, local=True)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _kb = await _world(db, tenant, restricted=False)
        await db.execute(
            text("UPDATE agent_run SET context = context || '{\"contains_restricted\": true}'")
        )
        assert not run.context.get("contains_restricted")
        await retrieve_context(
            db, agent=agent, tenant_id=tenant, frame={}, query_text=SECRET, run=run
        )
    assert embedders.cloud == []
    assert embedders.here == [SECRET]


@pytest.mark.parametrize("local", [True, False])
@pytest.mark.parametrize("restricted", [True, False])
async def test_a_note_of_a_restricted_run_is_embedded_here_and_says_so(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, restricted: bool, local: bool
) -> None:
    """Whatever the agent's model; also when a person rewords it, with the run gone."""
    embedders = _Embedders(monkeypatch, local=local)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _kb = await _world(db, tenant, restricted=restricted)
        note = await write_memory(
            db,
            tenant_id=tenant,
            agent=agent,
            tier="agent",
            content="SECRET heron nests by the river",
            source_run_id=run.id,
            model_locality="cloud",
        )
        assert bool(note.record_metadata.get(LOCAL_ONLY_KEY)) is restricted
        assert (note.embedding is None) is (restricted and not local)
        await db.delete(run)
        await db.flush()
        await edit_record(
            db, agent=agent, record=note, content="SECRET heron moved", member_id=uuid.uuid4()
        )
        assert (note.embedding is None) is (restricted and not local)
        assert len(embedders.cloud) == (0 if restricted else 2)
        if not restricted:
            return
        found = {
            where: await retrieve_context(
                db,
                agent=agent,
                tenant_id=tenant,
                frame={},
                query_text="where does the heron live now?",
                model_locality=where,
                asker=AUTOMATIC,
            )
            for where in ("local", "cloud")
        }
    assert "heron moved" in found["local"]
    assert "heron" not in found["cloud"]


async def test_an_older_note_of_a_restricted_run_gets_the_mark_when_it_is_reworded(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    embedders = _Embedders(monkeypatch, local=True)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _kb = await _world(db, tenant, restricted=True)
        store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id)
        db.add(store)
        await db.flush()
        note = m.MemoryRecord(
            tenant_id=tenant,
            store_id=store.id,
            content="SECRET old",
            written_by=agent.id,
            source_run_id=run.id,
        )
        db.add(note)
        await db.flush()
        await edit_record(
            db, agent=agent, record=note, content="SECRET new", member_id=uuid.uuid4()
        )
        assert note.record_metadata[LOCAL_ONLY_KEY] is True
    assert (embedders.cloud, embedders.here) == ([], ["SECRET new"])


async def test_a_note_without_a_vector_is_found_by_its_words_among_many(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Newer notes with a vector would fill every place."""
    _Embedders(monkeypatch, local=True)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _run, _kb = await _world(db, tenant, restricted=False)
        store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id)
        db.add(store)
        await db.flush()
        for n in range(60):
            db.add(
                m.MemoryRecord(
                    tenant_id=tenant,
                    store_id=store.id,
                    content=f"Other note {n}",
                    written_by=agent.id,
                    embedding=[1.0 if i % 2 else -1.0 for i in range(EMBED_DIM)],
                )
            )
        for content in ("The heron nests by the river", "Nothing of the kind"):
            db.add(
                m.MemoryRecord(
                    tenant_id=tenant, store_id=store.id, content=content, written_by=agent.id
                )
            )
        await db.flush()
        found = await retrieve_context(
            db,
            agent=agent,
            tenant_id=tenant,
            frame={},
            query_text="tell me about the heron",
            asker=AUTOMATIC,
        )
    assert "heron nests" in found
    assert "Nothing of the kind" not in found


@pytest.mark.parametrize("count", [6, 60])
@pytest.mark.parametrize("asked_by_vector", [True, False])
async def test_notes_with_a_vector_are_recalled_as_before_there_was_a_search_by_words(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    asked_by_vector: bool,
    count: int,
) -> None:
    """Compared with the choice as it was, although the question's words are in the notes that
    are furthest and oldest. They are not even asked for while the notes read are all there are."""
    asked: list[str] = []
    words_wanted = router._words_wanted

    def noted(question: str) -> str:
        asked.append(question)
        return words_wanted(question)

    monkeypatch.setattr(router, "_words_wanted", noted)
    tenant = uuid.uuid4()
    question = [1.0] * EMBED_DIM if asked_by_vector else None
    now = dt.datetime.now(dt.UTC)
    async with app_session(tenant) as db:
        agent, _run, _kb = await _world(db, tenant, restricted=False)
        store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent.id)
        db.add(store)
        await db.flush()
        for n in range(count):
            db.add(
                m.MemoryRecord(
                    tenant_id=tenant,
                    store_id=store.id,
                    content=f"Note {n}" + (" on the heron" if n >= count - 3 else ""),
                    written_by=agent.id,
                    embedding=[1.0 if i >= n else -1.0 for i in range(EMBED_DIM)],
                    created_at=now - dt.timedelta(days=n),
                )
            )
        await db.flush()
        nearest: Any = m.MemoryRecord.created_at.desc()
        if question is not None:
            nearest = m.MemoryRecord.embedding.cosine_distance(question)
        before = list(
            await db.scalars(
                select(m.MemoryRecord)
                .where(m.MemoryRecord.store_id == store.id)
                .order_by(nearest)
                .limit(50)
            )
        )
        found = await retrieve_context(
            db,
            agent=agent,
            tenant_id=tenant,
            frame={},
            query_text="tell me about the heron",
            query_embedding=question,
            token_budget_per_tier=8,
            asker=AUTOMATIC,
        )
    chosen = router._trim_to_budget(before, question, 8)
    assert 1 < len(chosen) < len(before)
    assert found.splitlines()[1:] == [f"- {note.content}" for note in chosen]
    assert bool(asked) is (count > 50)


@pytest.mark.parametrize("restricted", [True, False])
async def test_an_external_index_gets_no_question_of_a_restricted_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, restricted: bool
) -> None:
    asked: list[Any] = []

    class _Index:
        async def search(self, *_a: Any, **kw: Any) -> list[Any]:
            asked.append(kw)
            return []

    async def resolve(*_a: Any, **_kw: Any) -> _Index:
        return _Index()

    embedders = _Embedders(monkeypatch, local=True)
    monkeypatch.setattr("oc8.knowledge.retrieval.resolve_vector_index", resolve)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, kb = await _world(db, tenant, restricted=restricted)
        kb.index_type, kb.credential_id = "fake_remote", uuid.uuid4()
        kb.embedding_model = LOCAL  # its vector may be made here, and still not leave
        await db.flush()
        skipped: list[str] = []
        await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text=SECRET, run=run, skipped_local=skipped
        )
    assert len(asked) == (0 if restricted else 1)
    assert skipped == (["Handbook"] if restricted else [])
    assert len(embedders.here) == (0 if restricted else 1)


@pytest.mark.parametrize("restricted", [True, False])
async def test_a_base_searched_by_words_in_vain_counts_as_skipped(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, restricted: bool
) -> None:
    _Embedders(monkeypatch, local=True)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _kb = await _world(db, tenant, restricted=restricted)
        skipped: list[str] = []
        found, _ = await retrieve_kb_context(
            db, agent=agent, tenant_id=tenant, query_text="greeting", run=run, skipped_local=skipped
        )
    assert ("says hello" in found) is not restricted
    assert skipped == (["Handbook"] if restricted else [])
