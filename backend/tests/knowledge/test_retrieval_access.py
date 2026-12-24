"""Retrieval returns only what the asking person may read at the source.

A data source that follows source access (`follow_source_access`) hides every
document whose `kb_document_access` row is missing, incomplete, or shares no
principal with the viewer. The viewer's principals come from the resolver the
source's capa contributes for its connector type; without one, nothing of that
source is visible. Sources that do not follow access, and chunks without a
source, are untouched.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import text

from oc8 import models as m
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.knowledge import access, retrieval
from oc8.knowledge.access import Viewer, viewer_for_run
from oc8.knowledge.retrieval import retrieve_kb_context, similar_chunks
from oc8.models.knowledge import EMBED_DIM
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member
from tests.connections.test_login_resolver import _delegate_from, _may_run
from tests.factories import _make_agent

pytestmark = pytest.mark.asyncio

QUERY = "what does the handbook say about overtime"
PLUGIN = "acl_test_plugin"
ACL_TYPE = "acl_test_source"
EVERYONE = "org:everyone"


def _vec(seed: int) -> list[float]:
    return [float((seed + i) % 23) for i in range(EMBED_DIM)]


def _near(rng: random.Random, spread: float) -> list[float]:
    """The question's vector plus noise: the larger `spread`, the farther."""
    return [x + rng.gauss(0.0, spread) for x in _vec(7)]


class _Router:
    async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
        return _vec(7)


class _Connector:
    type_id = ACL_TYPE
    label = "ACL test"
    carries_access = True


class _Resolver:
    family = ACL_TYPE

    def __init__(self) -> None:
        #: A member listed here is one the source itself confirms (their own
        #: login there); anyone else is unconfirmed.
        self.by_member: dict[uuid.UUID, set[str]] = {}
        self.calls = 0
        self.verified_only: list[bool] = []

    async def principals_for(
        self,
        db: Any,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID | None,
        data_source: m.DataSource,
        verified_only: bool,
    ) -> frozenset[str]:
        self.calls += 1
        self.verified_only.append(verified_only)
        confirmed = member_id is not None and member_id in self.by_member
        out = {EVERYONE} if confirmed or not verified_only else set()
        if member_id is not None:
            out |= self.by_member.get(member_id, set())
        return frozenset(out)


@pytest.fixture(autouse=True)
def _router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("oc8.knowledge.retrieval.get_model_router", lambda: _Router())


def _install(monkeypatch: pytest.MonkeyPatch, resolver: _Resolver | None) -> None:
    """A plugin this tenant may use, contributing the connector and, when
    given, the resolver for it."""
    contrib = PluginContributions(PLUGIN)
    contrib.add_connector(_Connector())  # type: ignore[arg-type]
    if resolver is not None:
        contrib.add_principal_resolver(resolver)
    contributions.record(contrib)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return [PLUGIN], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: name == PLUGIN)


@pytest.fixture(autouse=True)
def _forget_plugin() -> Iterator[None]:
    yield
    contributions.forget(PLUGIN)


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> _Resolver:
    r = _Resolver()
    _install(monkeypatch, r)
    return r


class _World:
    def __init__(self, db: Any, tenant: uuid.UUID) -> None:
        self.db = db
        self.tenant = tenant

    async def build(self, *, index_type: str = "internal") -> _World:
        self.agent = m.Agent(tenant_id=self.tenant, department_id=uuid.uuid4(), name="A")
        self.db.add(self.agent)
        await self.db.flush()
        self.kb = await self.base(index_type=index_type)
        self.following = m.DataSource(
            tenant_id=self.tenant,
            connector_type=ACL_TYPE,
            name="following",
            follow_source_access=True,
            # Most tests here are about who holds which principal, not about
            # the switch: organisation-wide documents reach everyone.
            org_wide_without_sign_in=True,
        )
        self.plain = m.DataSource(
            tenant_id=self.tenant, connector_type=ACL_TYPE, name="plain", follow_source_access=False
        )
        self.db.add_all([self.following, self.plain])
        await self.db.flush()
        return self

    async def base(self, *, index_type: str = "internal") -> m.KnowledgeBase:
        kb = m.KnowledgeBase(
            tenant_id=self.tenant,
            name=f"Base {uuid.uuid4().hex[:6]}",
            embedding_model="nomic-embed-text",
            index_type=index_type,
        )
        self.db.add(kb)
        await self.db.flush()
        self.db.add(
            m.KnowledgeGrant(
                tenant_id=self.tenant, kb_id=kb.id, grantee_type="agent", grantee_id=self.agent.id
            )
        )
        await self.db.flush()
        return kb

    async def doc(
        self,
        content: str,
        *,
        source: m.DataSource | None,
        principals: list[str] | None = None,
        complete: bool = True,
        seed: int = 7,
        embedding: list[float] | None = None,
        kb: m.KnowledgeBase | None = None,
    ) -> m.KbChunk:
        """One chunk. `principals` None writes no access row."""
        kb = kb or self.kb
        uri = f"doc://{content.replace(' ', '-')}"
        chunk = m.KbChunk(
            tenant_id=self.tenant,
            kb_id=kb.id,
            content=content,
            embedding=embedding if embedding is not None else _vec(seed),
            source_uri=uri,
            data_source_id=source.id if source is not None else None,
            chunk_metadata={"chunk_index": 0},
        )
        self.db.add(chunk)
        if principals is not None and source is not None:
            self.db.add(
                m.KbDocumentAccess(
                    tenant_id=self.tenant,
                    kb_id=kb.id,
                    data_source_id=source.id,
                    source_uri=uri,
                    principals=principals,
                    complete=complete,
                )
            )
        await self.db.flush()
        return chunk

    async def search(self, viewer: Viewer | None, **kw: Any) -> str:
        ctx, _ = await retrieve_kb_context(
            self.db,
            agent=self.agent,
            tenant_id=self.tenant,
            query_text=QUERY,
            frame={},
            model_locality="cloud",
            viewer=viewer,
            **kw,
        )
        return ctx


async def _world(db: Any, tenant: uuid.UUID, **kw: Any) -> _World:
    return await _World(db, tenant).build(**kw)


async def test_viewer_sees_only_documents_shared_with_their_principals(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna", "group:sales"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("sales group plan", source=w.following, principals=["group:sales"])
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        ctx = await w.search(Viewer(member_id=anna))
    assert "anna own memo" in ctx
    assert "sales group plan" in ctx
    assert "company wide handbook" in ctx
    assert "bob private note" not in ctx


async def test_no_person_sees_only_tenant_wide_documents(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        # No viewer at all is the tenant-only viewer, never "unfiltered".
        for viewer in (None, Viewer(member_id=None)):
            ctx = await w.search(viewer)
            assert "company wide handbook" in ctx
            assert "anna own memo" not in ctx


async def test_incomplete_access_is_hidden_from_everyone(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc(
            "partly mapped file",
            source=w.following,
            principals=[EVERYONE, "user:anna"],
            complete=False,
        )
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        for viewer in (None, Viewer(member_id=anna)):
            ctx = await w.search(viewer)
            assert "company wide handbook" in ctx
            assert "partly mapped file" not in ctx


async def test_missing_access_row_is_hidden(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    """The sync crashed between the content and the access write: no row."""
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("rowless document", source=w.following, principals=None)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        for viewer in (None, Viewer(member_id=anna)):
            ctx = await w.search(viewer)
            assert "company wide handbook" in ctx
            assert "rowless document" not in ctx


async def test_an_access_row_of_another_base_does_not_open_the_document(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    """The row is per (base, source, document): one base's row is not another's."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        other = await w.base()
        chunk = await w.doc("copied into two bases", source=w.following, principals=None)
        db.add(
            m.KbDocumentAccess(
                tenant_id=tenant,
                kb_id=other.id,
                data_source_id=w.following.id,
                source_uri=chunk.source_uri,
                principals=[EVERYONE],
                complete=True,
            )
        )
        await db.flush()
        ctx = await w.search(None, only_kb_ids=frozenset({w.kb.id}))
    assert "copied into two bases" not in ctx


async def test_sources_not_following_access_are_unchanged(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("plain source text", source=w.plain, principals=None)
        await w.doc("uploaded without source", source=None)
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        ctx = await w.search(None)
    assert "plain source text" in ctx
    assert "uploaded without source" in ctx
    assert "bob private note" not in ctx


async def test_no_resolver_means_nothing_restricted_is_visible(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connector is there, but no capa says who a person is for it."""
    _install(monkeypatch, None)
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("plain source text", source=w.plain, principals=None)
        for viewer in (None, Viewer(member_id=anna)):
            ctx = await w.search(viewer)
            assert "plain source text" in ctx
            assert "company wide handbook" not in ctx


async def test_a_resolver_for_another_plugins_connector_is_not_used(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the plugin that contributes the connector speaks for its people."""
    _install(monkeypatch, None)
    rogue = PluginContributions("rogue_plugin")
    rogue.add_principal_resolver(_Resolver())
    contributions.record(rogue)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return ["rogue_plugin", PLUGIN], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: True)
    tenant = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            w = await _world(db, tenant)
            await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
            ctx = await w.search(None)
    finally:
        contributions.forget("rogue_plugin")
    assert "company wide handbook" not in ctx


async def test_a_plugins_resolver_for_a_core_connector_is_ignored(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A core connector type has no plugin owner, even when a plugin claims it."""

    class _Website(_Connector):
        type_id = "website"

    class _WebsiteResolver(_Resolver):
        family = "website"

    claimer = PluginContributions(PLUGIN)
    claimer.add_connector(_Website())  # type: ignore[arg-type]
    claimer.add_principal_resolver(_WebsiteResolver())
    contributions.record(claimer)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return [PLUGIN], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: True)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        site = m.DataSource(
            tenant_id=tenant, connector_type="website", name="site", follow_source_access=True
        )
        db.add(site)
        await db.flush()
        await w.doc("website page for everyone", source=site, principals=[EVERYONE])
        ctx = await w.search(None)
    assert "website page for everyone" not in ctx


async def test_only_the_winning_plugins_resolver_is_used(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two usable plugins contribute the same connector type: the one
    `resolve_connector` picks (the last) owns it, and only its resolver
    counts."""

    class _Nobody(_Resolver):
        async def principals_for(self, *args: Any, **kwargs: Any) -> frozenset[str]:
            self.calls += 1
            return frozenset({"org:nobody"})

    loser, winner = _Resolver(), _Nobody()
    for name, res in (("first_plugin", loser), ("last_plugin", winner)):
        contrib = PluginContributions(name)
        contrib.add_connector(_Connector())  # type: ignore[arg-type]
        contrib.add_principal_resolver(res)
        contributions.record(contrib)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return ["first_plugin", "last_plugin"], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: True)
    tenant = uuid.uuid4()
    try:
        async with app_session(tenant) as db:
            w = await _world(db, tenant)
            await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
            await w.doc("nobody list", source=w.following, principals=["org:nobody"])
            ctx = await w.search(None)
    finally:
        contributions.forget("first_plugin")
        contributions.forget("last_plugin")
    assert "nobody list" in ctx
    assert "company wide handbook" not in ctx
    assert (loser.calls, winner.calls) == (0, 1)


async def test_a_resolver_failing_on_sql_hides_only_its_own_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its savepoint rolls back; the search goes on in the same transaction."""
    other_type = "acl_test_other"

    class _Other(_Connector):
        type_id = other_type

    class _OtherResolver(_Resolver):
        family = other_type

    class _BadSql(_Resolver):
        async def principals_for(self, db: Any, **kwargs: Any) -> frozenset[str]:
            await db.execute(text("SELECT * FROM no_such_table_for_access"))
            return frozenset({EVERYONE})

    _install(monkeypatch, _BadSql())
    contrib = contributions._catalogue[PLUGIN]
    contrib.add_connector(_Other())  # type: ignore[arg-type]
    contrib.add_principal_resolver(_OtherResolver())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        healthy = m.DataSource(
            tenant_id=tenant,
            connector_type=other_type,
            name="ok",
            follow_source_access=True,
            org_wide_without_sign_in=True,
        )
        db.add(healthy)
        await db.flush()
        await w.doc("broken source handbook", source=w.following, principals=[EVERYONE])
        await w.doc("healthy source handbook", source=healthy, principals=[EVERYONE])
        await w.doc("plain source text", source=w.plain)
        ctx = await w.search(None)
    assert "healthy source handbook" in ctx
    assert "plain source text" in ctx
    assert "broken source handbook" not in ctx


async def test_a_failing_resolver_shows_nothing_of_its_source(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Broken(_Resolver):
        async def principals_for(self, *args: Any, **kwargs: Any) -> frozenset[str]:
            raise RuntimeError("directory unreachable")

    _install(monkeypatch, _Broken())
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("plain source text", source=w.plain, principals=None)
        ctx = await w.search(None)
    assert "plain source text" in ctx
    assert "company wide handbook" not in ctx


async def test_principals_are_resolved_once_per_search(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        second = await w.base()
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("second base handbook", source=w.following, principals=[EVERYONE], kb=second)
        ctx = await w.search(None)
    assert "company wide handbook" in ctx and "second base handbook" in ctx
    assert resolver.calls == 1


async def test_narrow_viewer_still_gets_their_top_hits(
    app_session: AppSessionFactory, resolver: _Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review Focus 3: 200 chunks, 10 visible, through the HNSW index.

    The hidden chunks sit nearest the question, and the scan's first batch
    (`ef_search`) is far smaller than the hidden share, so only a scan that
    keeps going past the filtered-out rows finds the viewer's ten."""
    monkeypatch.setattr(retrieval, "INDEX_MIN_CHUNKS", 5)
    monkeypatch.setattr(retrieval, "_CANDIDATE_LIMIT", 10)
    monkeypatch.setattr(retrieval, "HNSW_EF_SEARCH", 10)
    monkeypatch.setattr(retrieval, "_index_skipped_until", {})
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        # Distinct vectors: a graph of many identical ones cannot be walked.
        rng = random.Random(3)
        for i in range(190):
            await w.doc(
                f"hidden paragraph {i}",
                source=w.following,
                principals=["user:bob"],
                embedding=_near(rng, 0.5),
            )
        for i in range(10):
            await w.doc(
                f"visible paragraph {i}",
                source=w.following,
                principals=["user:anna"],
                embedding=_near(rng, 4.0),
            )
        ctx = await w.search(Viewer(member_id=anna))
    for i in range(10):
        assert f"visible paragraph {i}" in ctx
    assert "hidden paragraph" not in ctx
    # The index answered with the full candidate count; nothing fell back.
    assert w.kb.id not in retrieval._index_skipped_until


async def test_an_external_index_holding_a_following_source_is_not_searched(
    app_session: AppSessionFactory, resolver: _Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A remote index cannot filter by access: such a base is left out."""
    searched: list[uuid.UUID] = []

    async def _external(db: Any, *, kb: m.KnowledgeBase, **_: Any) -> list[retrieval._Hit]:
        searched.append(kb.id)
        return [
            retrieval._Hit(
                kb_id=kb.id,
                content="remote secret",
                source_uri="x://1",
                classification="internal",
                score=1.0,
            )
        ]

    monkeypatch.setattr(retrieval, "_search_external", _external)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant, index_type="some_index")
        db.add(
            m.KbDocumentAccess(
                tenant_id=tenant,
                kb_id=w.kb.id,
                data_source_id=w.following.id,
                source_uri="doc://x",
                principals=[EVERYONE],
                complete=True,
            )
        )
        await db.flush()
        open_kb = await w.base(index_type="some_index")
        ctx = await w.search(None)
    assert searched == [open_kb.id]
    assert "remote secret" in ctx  # the other base still answers


async def test_similar_chunks_hide_what_the_viewer_may_not_see(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        probe = await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("anna own memo", source=w.following, principals=["user:anna"], seed=8)
        await w.doc("bob private note", source=w.following, principals=["user:bob"], seed=8)
        await w.doc("plain source text", source=w.plain, seed=9)
        secret = await w.doc("bob second note", source=w.following, principals=["user:bob"])

        async def _similar(viewer: Viewer | None, chunk: m.KbChunk) -> list[str] | None:
            rows = await similar_chunks(
                db, tenant_id=tenant, kb_id=w.kb.id, chunk_id=chunk.id, limit=10, viewer=viewer
            )
            return None if rows is None else sorted(r.content for r in rows)

        assert await _similar(Viewer(member_id=anna), probe) == [
            "anna own memo",
            "plain source text",
        ]
        assert await _similar(None, probe) == ["plain source text"]
        # A chunk the viewer may not see is not there to compare against.
        assert await _similar(Viewer(member_id=anna), secret) is None


# ------------------------------------------------------------------ viewer_for_run


async def _run(
    app_session: AppSessionFactory, *, source: str, context: dict[str, Any]
) -> tuple[m.Agent, uuid.UUID, uuid.UUID]:
    """(agent, anna, run id): a run in anna's chat session."""
    agent = await _make_agent(app_session)
    anna = await member(app_session, agent.tenant_id, "anna@acme.test")
    async with app_session(agent.tenant_id) as db:
        session = m.ChatSession(tenant_id=agent.tenant_id, agent_id=agent.id, member_id=anna)
        db.add(session)
        await db.flush()
        ctx = {
            k: (str(session.id) if v == "<session>" else str(anna) if v == "<anna>" else v)
            for k, v in context.items()
        }
        run = m.AgentRun(tenant_id=agent.tenant_id, agent_id=agent.id, source=source, context=ctx)
        db.add(run)
        await db.flush()
        return agent, anna, run.id


LIVE_CHAT = {
    "originating_operator": "anna@acme.test",
    "for_member": "<anna>",
    "chat_session_id": "<session>",
    "door": "web",
}


@pytest.mark.parametrize(
    ("source", "context"),
    [
        ("cron", {"on_behalf_of": "<anna>"}),
        ("event", {"on_behalf_of": "<anna>", "trigger_id": str(uuid.uuid4())}),
        ("chat", {**LIVE_CHAT, "trigger_id": str(uuid.uuid4())}),
        ("handoff", {**LIVE_CHAT, "on_behalf_of": "<anna>"}),
        ("manual", {"on_behalf_of": "<anna>"}),
        ("decision", {**LIVE_CHAT, "on_behalf_of": "<anna>"}),
        ("webhook", {**LIVE_CHAT, "on_behalf_of": "<anna>"}),
    ],
    ids=["scheduled", "trigger", "triggered-chat", "handoff", "manual", "decision", "webhook"],
)
async def test_viewer_for_run_is_tenant_only_for_scheduled_trigger_and_handoff_runs(
    app_session: AppSessionFactory, source: str, context: dict[str, Any]
) -> None:
    agent, _anna, run_id = await _run(app_session, source=source, context=context)
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert await viewer_for_run(db, run) == Viewer(member_id=None)
        assert await viewer_for_run(db, None) == Viewer(member_id=None)


async def test_viewer_for_run_is_the_chat_member_for_a_live_turn(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, run_id = await _run(app_session, source="chat", context=LIVE_CHAT)
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, run_id)
        assert await viewer_for_run(db, run) == Viewer(member_id=anna)


async def test_viewer_for_run_is_the_chat_member_for_a_delegation_from_a_live_turn(
    app_session: AppSessionFactory,
) -> None:
    """The causal chain reaches anna's live web turn, and she may run the agent."""
    agent, anna, chat_run = await _run(app_session, source="chat", context=LIVE_CHAT)
    await _may_run(app_session, agent, anna)
    sub_run = await _delegate_from(app_session, agent, chat_run, 1)
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, sub_run)
        assert run is not None and run.source == "delegation"
        assert await viewer_for_run(db, run) == Viewer(member_id=anna)


async def test_viewer_for_run_is_tenant_only_for_a_delegation_from_a_scheduled_run(
    app_session: AppSessionFactory,
) -> None:
    agent, anna, cron_run = await _run(
        app_session, source="cron", context={"on_behalf_of": "<anna>"}
    )
    await _may_run(app_session, agent, anna)
    sub_run = await _delegate_from(app_session, agent, cron_run, 1)
    async with app_session(agent.tenant_id) as db:
        run = await db.get(m.AgentRun, sub_run)
        assert run is not None and run.source == "delegation"
        assert await viewer_for_run(db, run) == Viewer(member_id=None)


# --- org_wide_without_sign_in: who sees organisation-wide documents ---


@pytest.mark.parametrize("org_wide", [False, True])
async def test_org_wide_documents_without_sign_in_follow_the_switch(
    app_session: AppSessionFactory, resolver: _Resolver, org_wide: bool
) -> None:
    """Off: a run without a person and a member the source does not confirm
    see nothing restricted; a confirmed member still does. On: all of them
    see the organisation-wide documents."""
    tenant, anna, lena = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        w.following.org_wide_without_sign_in = org_wide
        await db.flush()
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("plain source text", source=w.plain)
        nobody = await w.search(None)
        unconfirmed = await w.search(Viewer(member_id=lena))
        confirmed = await w.search(Viewer(member_id=anna))
    assert ("company wide handbook" in nobody) is org_wide
    assert ("company wide handbook" in unconfirmed) is org_wide
    assert "company wide handbook" in confirmed
    assert "anna own memo" in confirmed
    assert "anna own memo" not in nobody + unconfirmed
    for ctx in (nobody, unconfirmed, confirmed):
        assert "plain source text" in ctx
    assert set(resolver.verified_only) == {not org_wide}


async def test_visible_principals_takes_verified_only_from_the_source(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        nobody = Viewer(member_id=None)
        w.following.org_wide_without_sign_in = False
        off = await access.visible_principals(db, viewer=nobody, data_source=w.following)
        w.following.org_wide_without_sign_in = True
        on = await access.visible_principals(db, viewer=nobody, data_source=w.following)
        # An explicit answer wins over the source's setting.
        asked = await access.visible_principals(
            db, viewer=nobody, data_source=w.following, verified_only=True
        )
    assert off == frozenset()
    assert on == {EVERYONE}
    assert asked == frozenset()
    assert resolver.verified_only == [True, False, True]
