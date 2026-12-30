"""What a run with restricted content searches with reaches a local embedding model only,
whichever model the run itself talks to."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text

from oc8 import models as m
from oc8.agent.harness.caps import ModelCaps
from oc8.agent.preamble import build_run_preamble
from oc8.config import get_settings
from oc8.copilot.agent_match import clear_embedding_cache, rank_texts
from oc8.knowledge.retrieval import retrieve_kb_context
from oc8.memory.router import learned_lessons_for, retrieve_context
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
