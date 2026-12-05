"""The admin chunk views show only what the calling admin may open at the
source: the same filter retrieval applies, so an admin is no back door to a
document the source hides from them."""

from __future__ import annotations

import uuid

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8.api.v1.knowledge import _caller_viewer
from oc8.auth import get_identity_provider
from oc8.auth.principal import Principal
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member
from tests.knowledge.test_retrieval_access import (
    EVERYONE,
    _forget_plugin,  # noqa: F401  (autouse: unregisters the test plugin)
    _install,
    _Resolver,
    _router,  # noqa: F401  (autouse: stubs the embedding router)
    _vec,
    _world,
)

pytestmark = pytest.mark.asyncio

SUBJECT = "op"


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> _Resolver:
    r = _Resolver()
    _install(monkeypatch, r)
    return r


def _headers(tenant: uuid.UUID, subject: str = SUBJECT, kind: str | None = None) -> dict[str, str]:
    token = get_identity_provider().mint(
        tenant_id=tenant,
        subject=subject,
        role="org_admin",
        kind=kind or "operator",  # type: ignore[arg-type]
    )
    return {"Authorization": f"Bearer {token}"}


async def test_admin_chunk_list_hides_documents_the_admin_cannot_open(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, SUBJECT)
    resolver.by_member[admin] = {"user:op"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.doc("admin own memo", source=w.following, principals=["user:op"])
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
        await w.doc("bob private note", source=w.following, principals=["user:bob"])
        await w.doc("carol private note", source=w.following, principals=["user:carol"])
        await w.doc("unmapped file", source=w.following)
        await w.doc("plain source note", source=w.plain)
        await w.doc("uploaded note", source=None)
        kb_id = w.kb.id

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get(f"/api/v1/knowledge/bases/{kb_id}/chunks", headers=_headers(tenant))
    assert r.status_code == 200, r.text
    body = r.json()
    shown = {i["content"] for i in body["items"]}
    assert shown == {
        "admin own memo",
        "company wide handbook",
        "plain source note",
        "uploaded note",
    }
    assert body["totalCount"] == 4
    assert body["hiddenBySourceAccess"] == 3


async def test_chunk_list_without_a_following_source_hides_nothing(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        await w.db.delete(w.following)
        await w.doc("uploaded note", source=None)
        kb_id = w.kb.id
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get(f"/api/v1/knowledge/bases/{kb_id}/chunks", headers=_headers(tenant))
    assert r.status_code == 200, r.text
    assert r.json()["hiddenBySourceAccess"] == 0
    assert r.json()["totalCount"] == 1


async def test_similar_chunks_never_returns_a_hidden_document(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, SUBJECT)
    resolver.by_member[admin] = {"user:op"}
    async with app_session(tenant) as db:
        w = await _world(db, tenant)
        mine = await w.doc("admin own memo", source=w.following, principals=["user:op"], seed=1)
        await w.doc("company wide handbook", source=w.following, principals=[EVERYONE], seed=2)
        hidden = await w.doc(
            "bob private note", source=w.following, principals=["user:bob"], seed=1
        )
        kb_id, mine_id, hidden_id = w.kb.id, mine.id, hidden.id
        assert _vec(1) == hidden.embedding  # the hidden one is the nearest neighbour

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            base = f"/api/v1/knowledge/bases/{kb_id}/chunks"
            near = await c.get(f"{base}/{mine_id}/similar", headers=_headers(tenant))
            from_hidden = await c.get(f"{base}/{hidden_id}/similar", headers=_headers(tenant))
    assert near.status_code == 200, near.text
    assert [i["content"] for i in near.json()] == ["company wide handbook"]
    assert from_hidden.status_code == 404


async def _seed_mixed(db: object, tenant: uuid.UUID) -> uuid.UUID:
    w = await _world(db, tenant)
    await w.doc("admin own memo", source=w.following, principals=["user:op"])
    await w.doc("company wide handbook", source=w.following, principals=[EVERYONE])
    await w.doc("bob private note", source=w.following, principals=["user:bob"])
    await w.doc("unmapped file", source=w.following)
    await w.doc("plain source note", source=w.plain)
    return w.kb.id


async def _get(tenant: uuid.UUID, path: str, **headers: object) -> dict | list:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get(path, headers=_headers(tenant, **headers))  # type: ignore[arg-type]
    assert r.status_code == 200, r.text
    return r.json()


async def test_admin_without_a_member_row_sees_only_tenant_wide_documents(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb_id = await _seed_mixed(db, tenant)
    body = await _get(tenant, f"/api/v1/knowledge/bases/{kb_id}/chunks")
    assert {i["content"] for i in body["items"]} == {  # type: ignore[index]
        "company wide handbook",
        "plain source note",
    }
    # Every chunk of a following source that is not tenant-wide: own memo,
    # bob's note and the file without an access row.
    assert body["hiddenBySourceAccess"] == 3  # type: ignore[index]
    docs = await _get(tenant, f"/api/v1/knowledge/bases/{kb_id}/documents")
    assert sorted(d["sourceUri"] for d in docs) == [  # type: ignore[union-attr]
        "doc://company-wide-handbook",
        "doc://plain-source-note",
    ]


async def test_only_an_operator_maps_to_a_member(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, SUBJECT)
    resolver.by_member[admin] = {"user:op"}
    async with app_session(tenant) as db:
        kb_id = await _seed_mixed(db, tenant)
    as_operator = await _get(tenant, f"/api/v1/knowledge/bases/{kb_id}/chunks")
    assert "admin own memo" in {i["content"] for i in as_operator["items"]}  # type: ignore[index]
    # No role gate lets a plugin reach these routes today, so the helper that
    # every route uses is what must not map its subject onto the member.
    async with app_session(tenant) as db:
        for kind, expected in (("operator", admin), ("plugin", None), ("agent", None)):
            principal = Principal(
                subject=SUBJECT,
                tenant_id=tenant,
                role="org_admin",
                kind=kind,  # type: ignore[arg-type]
            )
            assert (await _caller_viewer(db, principal)).member_id == expected


async def test_a_hidden_document_is_not_in_the_document_list(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, SUBJECT)
    resolver.by_member[admin] = {"user:op"}
    async with app_session(tenant) as db:
        kb_id = await _seed_mixed(db, tenant)
    docs = await _get(tenant, f"/api/v1/knowledge/bases/{kb_id}/documents?includeDeleted=true")
    uris = {d["sourceUri"] for d in docs}  # type: ignore[union-attr]
    assert uris == {
        "doc://admin-own-memo",
        "doc://company-wide-handbook",
        "doc://plain-source-note",
    }
