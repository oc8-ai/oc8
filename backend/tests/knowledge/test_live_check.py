"""The live access check: right before answering, the source is asked again
whether the person can still read the top documents.

The stored access lists can be up to one permission sweep old for a revoke.
For a person with their own login at the source, the capa's `AccessVerifier`
re-asks the source for the top documents (at most `LIVE_CHECK_MAX_DOCUMENTS`)
within `LIVE_CHECK_BUDGET` seconds. Only an explicit "no longer readable"
drops a hit. A timeout, an error, or "no own login" keeps the stored decision,
which is already fail closed. The check never adds a hit.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.knowledge import access
from oc8.knowledge.access import Viewer
from oc8.knowledge.retrieval import similar_chunks
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member
from tests.knowledge.test_retrieval_access import (
    ACL_TYPE,
    EVERYONE,
    PLUGIN,
    _Connector,
    _forget_plugin,  # noqa: F401  (autouse: unregisters the test plugin)
    _Resolver,
    _router,  # noqa: F401  (autouse: stubs the embedding router)
    _world,
)

pytestmark = pytest.mark.asyncio


class _Verifier:
    """Answers as the source would: `denied` is what the person lost."""

    family = ACL_TYPE

    def __init__(self) -> None:
        self.denied: set[str] = set()
        self.extra: dict[str, bool] = {}
        self.delay = 0.0
        self.error: Exception | None = None
        self.no_login = False
        self.calls: list[tuple[uuid.UUID, uuid.UUID, list[str]]] = []

    async def verify(
        self,
        db: Any,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID,
        data_source: m.DataSource,
        source_uris: list[str],
    ) -> dict[str, bool] | None:
        self.calls.append((member_id, data_source.id, list(source_uris)))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.no_login:
            return None
        out = {uri: uri not in self.denied for uri in source_uris}
        out.update(self.extra)
        return out

    @property
    def asked(self) -> list[str]:
        return [uri for _, _, uris in self.calls for uri in uris]


@pytest.fixture
def resolver() -> _Resolver:
    return _Resolver()


@pytest.fixture
def verifier(monkeypatch: pytest.MonkeyPatch, resolver: _Resolver) -> _Verifier:
    v = _Verifier()
    contrib = PluginContributions(PLUGIN)
    contrib.add_connector(_Connector())  # type: ignore[arg-type]
    contrib.add_principal_resolver(resolver)
    contrib.add_access_verifier(v)
    contributions.record(contrib)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return [PLUGIN], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: name == PLUGIN)
    return v


def _uri(content: str) -> str:
    return f"doc://{content.replace(' ', '-')}"


async def test_live_check_drops_a_hit_the_person_lost_access_to(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.denied = {_uri("anna old memo")}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna old memo", source=w.following, principals=["user:anna"])
        await w.doc("anna new memo", source=w.following, principals=["user:anna"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        ctx = await w.search(Viewer(member_id=anna))
        stored = await db.scalar(
            m.KbDocumentAccess.__table__.select()
            .with_only_columns(m.KbDocumentAccess.principals)
            .where(m.KbDocumentAccess.source_uri == _uri("anna old memo"))
        )
    assert "anna old memo" not in ctx
    assert "anna new memo" in ctx
    assert "company wide handbook" in ctx
    assert [c[0] for c in verifier.calls] == [anna]
    # A read-time filter only: the stored list is the sweep's to change.
    assert stored == ["user:anna"]


async def test_live_check_timeout_keeps_the_stored_decision(
    app_session: AppSessionFactory,
    resolver: _Resolver,
    verifier: _Verifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(access, "LIVE_CHECK_BUDGET", 0.05)
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.denied = {_uri("anna old memo")}
    verifier.delay = 5.0
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna old memo", source=w.following, principals=["user:anna"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        started = asyncio.get_running_loop().time()
        ctx = await w.search(Viewer(member_id=anna))
        took = asyncio.get_running_loop().time() - started
    assert "anna old memo" in ctx
    assert "company wide handbook" in ctx
    assert took < 2.0


async def test_a_failing_verifier_keeps_the_stored_decision(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.error = RuntimeError("source unreachable")
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        ctx = await w.search(Viewer(member_id=anna))
    assert "anna own memo" in ctx
    # Kept means the stored decision, which still hides what it hid.
    assert "bob private note" not in ctx


async def test_live_check_never_adds_hits(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    # The source claims Anna may read Bob's note and a file oc8 never stored.
    verifier.extra = {_uri("bob private note"): True, "doc://elsewhere": True}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        ctx = await w.search(Viewer(member_id=anna))
    assert "anna own memo" in ctx
    assert "bob private note" not in ctx
    assert _uri("bob private note") not in verifier.asked


async def test_no_own_login_skips_the_live_check(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.no_login = True
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna own memo", source=w.following, principals=["user:anna"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        ctx = await w.search(Viewer(member_id=anna))
    assert "anna own memo" in ctx
    assert "company wide handbook" in ctx


async def test_runs_without_a_person_skip_the_live_check(
    app_session: AppSessionFactory, verifier: _Verifier
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        for viewer in (None, Viewer(member_id=None)):
            assert "company wide handbook" in await w.search(viewer)
    assert verifier.calls == []


async def test_sources_not_following_access_are_never_checked(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    verifier.denied = {_uri("plain source note"), _uri("uploaded note")}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("plain source note", source=w.plain)
        await w.doc("uploaded note", source=None)
        ctx = await w.search(Viewer(member_id=anna))
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        mixed = await w.search(Viewer(member_id=anna))
    assert "plain source note" in ctx and "uploaded note" in ctx
    assert "plain source note" in mixed and "uploaded note" in mixed
    assert verifier.asked == [_uri("company wide handbook")]


async def test_never_more_than_ten_documents_are_checked(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    names = [f"shared memo {i}" for i in range(13)]
    # The source denies everything it is asked about.
    verifier.denied = {_uri(n) for n in names}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        for i, name in enumerate(names):
            await w.doc(name, source=w.following, principals=[EVERYONE], seed=7 + i)
        ctx = await w.search(Viewer(member_id=anna))
    assert len(verifier.asked) == access.LIVE_CHECK_MAX_DOCUMENTS
    assert len(set(verifier.asked)) == len(verifier.asked)
    # The unchecked rest keeps its stored decision.
    kept = [n for n in names if f"- {n} (" in ctx]
    assert len(kept) == len(names) - access.LIVE_CHECK_MAX_DOCUMENTS
    assert not {_uri(n) for n in kept} & set(verifier.asked)


async def test_a_verifier_of_another_plugin_is_never_used(
    app_session: AppSessionFactory, resolver: _Resolver, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = PluginContributions(PLUGIN)
    owner.add_connector(_Connector())  # type: ignore[arg-type]
    owner.add_principal_resolver(resolver)
    contributions.record(owner)
    stranger = PluginContributions("acl_stranger")
    rogue = _Verifier()
    rogue.denied = {_uri("anna own memo")}
    stranger.add_access_verifier(rogue)
    contributions.record(stranger)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return [PLUGIN, "acl_stranger"], []

    monkeypatch.setattr(access, "knowledge_plugin_gate", _gate)
    monkeypatch.setattr(access, "load_contributing_plugin", lambda name: True)
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    try:
        async with app_session(tenant) as db:
            w = await _world(db, tenant)
            await w.doc("anna own memo", source=w.following, principals=["user:anna"])
            ctx = await w.search(Viewer(member_id=anna))
    finally:
        contributions.forget("acl_stranger")
    assert "anna own memo" in ctx
    assert rogue.calls == []


async def test_dropped_hits_are_counted_in_the_log_without_names(
    app_session: AppSessionFactory,
    resolver: _Resolver,
    verifier: _Verifier,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.denied = {_uri("anna old memo")}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("anna old memo", source=w.following, principals=["user:anna"])
        await w.doc("anna new memo", source=w.following, principals=["user:anna"])
        with caplog.at_level(logging.INFO, logger="oc8.knowledge.access"):
            await w.search(Viewer(member_id=anna))
    lines = [r.getMessage() for r in caplog.records if r.name == "oc8.knowledge.access"]
    assert any("dropped 1 of 2" in line for line in lines), lines
    assert not any("memo" in line for line in lines)


async def test_similar_chunks_drop_what_the_source_now_denies(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant, anna = uuid.uuid4(), uuid.uuid4()
    resolver.by_member[anna] = {"user:anna"}
    verifier.denied = {_uri("anna old memo")}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        mine = await w.doc("anna new memo", source=w.following, principals=["user:anna"], seed=1)
        old = await w.doc("anna old memo", source=w.following, principals=["user:anna"], seed=1)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE], seed=2)
        near = await similar_chunks(
            db, tenant_id=tenant, kb_id=w.kb.id, chunk_id=mine.id, viewer=Viewer(member_id=anna)
        )
        from_old = await similar_chunks(
            db, tenant_id=tenant, kb_id=w.kb.id, chunk_id=old.id, viewer=Viewer(member_id=anna)
        )
    assert near is not None
    assert [r.content for r in near] == ["company wide handbook"]
    assert from_old is None


def _headers(tenant: uuid.UUID, subject: str) -> dict[str, str]:
    token = get_identity_provider().mint(
        tenant_id=tenant, subject=subject, role="org_admin", kind="operator"
    )
    return {"Authorization": f"Bearer {token}"}


async def test_admin_lists_drop_what_the_source_now_denies(
    app_session: AppSessionFactory, resolver: _Resolver, verifier: _Verifier
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, "op")
    resolver.by_member[admin] = {"user:op"}
    verifier.denied = {_uri("admin old memo")}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("admin old memo", source=w.following, principals=["user:op"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        kb_id = w.kb.id
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            base = f"/api/v1/knowledge/bases/{kb_id}"
            chunks = await c.get(f"{base}/chunks", headers=_headers(tenant, "op"))
            docs = await c.get(f"{base}/documents", headers=_headers(tenant, "op"))
    assert chunks.status_code == 200, chunks.text
    body = chunks.json()
    assert [i["content"] for i in body["items"]] == ["company wide handbook"]
    assert body["totalCount"] == 1
    assert body["hiddenBySourceAccess"] == 2
    assert docs.status_code == 200, docs.text
    assert [d["sourceUri"] for d in docs.json()] == [_uri("company wide handbook")]
    assert {c[0] for c in verifier.calls} == {admin}
