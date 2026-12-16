"""A data source that follows the source's own permissions, as the data source
page sees it: the switch (PATCH, audited), the access report on the source
list, the hint to connect one's own login on the chunk list, and the
certificate an app login signs in with (shown, its private key never)."""

from __future__ import annotations

import base64
import datetime as dt
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.knowledge import access
from oc8.knowledge.access import TENANT_ONLY
from oc8.knowledge.connectors import registry
from oc8.knowledge.connectors.base import DocumentAccess, ValidationResult
from oc8.knowledge.ingest import ACCESS_SWEEP_JOB, AccessRead, apply_access_sweep
from oc8.knowledge.retrieval import source_access_condition
from oc8.main import create_app
from oc8.oauth import http as oauth_http
from oc8.oauth.errors import OAuthReauthRequired
from oc8.secrets.service import resolve_secret
from tests.conftest import AppSessionFactory
from tests.connections.helpers import member

pytestmark = pytest.mark.asyncio

PLUGIN = "source_access_api_plugin"
FOLLOWING_TYPE = "acl_api_source"
PLAIN_TYPE = "plain_api_source"
EVERYONE = "org:everyone"
SUBJECT = "op"
CONNECT = "acme-login"
#: When the test jobs finished, set by hand: rows written in one transaction
#: would otherwise share `now()`.
_AT = dt.datetime(2026, 12, 3, 2, 0, tzinfo=dt.UTC)


class _Connector:
    requires_oauth: str | None = None
    description = "test connector"
    config_schema: dict[str, Any] = {"type": "object", "properties": {}}

    def __init__(self, type_id: str, *, carries: bool, sweeps: bool = False) -> None:
        self.type_id = type_id
        self.label = type_id
        if carries:
            self.carries_access = True
        if sweeps:
            self.sweep_access = self._sweep

    async def _sweep(self, config: Any, auth: Any, uris: list[str]) -> Any:  # pragma: no cover
        if False:
            yield None

    async def validate(self, config: dict[str, Any], auth: Any = None) -> ValidationResult:
        return ValidationResult(ok=True)


class _Resolver:
    family = FOLLOWING_TYPE

    def __init__(self) -> None:
        #: Members with their own login at the source: no hint for them.
        self.connected: set[uuid.UUID] = set()
        #: When set, `verified_only` is honoured: nobody in particular then
        #: holds nothing. Off, everyone holds `EVERYONE` as before.
        self.strict = False

    async def principals_for(
        self,
        db: Any,
        *,
        tenant_id: uuid.UUID,
        member_id: uuid.UUID | None,
        data_source: Any,
        verified_only: bool,
    ) -> frozenset[str]:
        if self.strict and verified_only and member_id not in self.connected:
            return frozenset()
        return frozenset({EVERYONE})

    async def connect_hint(
        self, db: Any, *, tenant_id: uuid.UUID, member_id: uuid.UUID, data_source: Any
    ) -> str | None:
        return None if member_id in self.connected else CONNECT


@pytest.fixture
def resolver(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Resolver]:
    """A plugin this tenant may use: one connector that carries access (and
    can sweep it), one that does not, and the resolver for the first."""
    r = _Resolver()
    contrib = PluginContributions(PLUGIN)
    contrib.add_connector(_Connector(FOLLOWING_TYPE, carries=True, sweeps=True))  # type: ignore[arg-type]
    contrib.add_connector(_Connector(PLAIN_TYPE, carries=False))  # type: ignore[arg-type]
    contrib.add_principal_resolver(r)
    contributions.record(contrib)

    async def _gate(db: Any, tenant_id: uuid.UUID) -> tuple[list[str], list[Any]]:
        return [PLUGIN], []

    for module in (access, registry):
        monkeypatch.setattr(module, "knowledge_plugin_gate", _gate)
        monkeypatch.setattr(module, "load_contributing_plugin", lambda name: name == PLUGIN)
    monkeypatch.setattr(registry, "find_plugin", lambda name: None)
    yield r
    contributions.forget(PLUGIN)


class _Queue:
    def __init__(self) -> None:
        self.enqueued: list[uuid.UUID] = []

    async def enqueue(self, *, run_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
        self.enqueued.append(run_id)


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _Queue:
    q = _Queue()
    monkeypatch.setattr("oc8.api.v1.knowledge.get_ingestion_queue", lambda: q)
    return q


def _headers(tenant: uuid.UUID, subject: str = SUBJECT, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _call(
    tenant: uuid.UUID,
    method: str,
    path: str,
    *,
    subject: str = SUBJECT,
    role: str = "org_admin",
    **kw: Any,
) -> httpx.Response:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            return await c.request(
                method, f"/api/v1{path}", headers=_headers(tenant, subject, role), **kw
            )


async def _source(
    db: Any,
    tenant: uuid.UUID,
    connector_type: str = FOLLOWING_TYPE,
    *,
    follow: bool = False,
    org_wide: bool = False,
) -> m.DataSource:
    ds = m.DataSource(
        tenant_id=tenant,
        connector_type=connector_type,
        name=connector_type,
        connected=True,
        follow_source_access=follow,
        org_wide_without_sign_in=org_wide,
    )
    db.add(ds)
    await db.flush()
    return ds


async def _base(db: Any, tenant: uuid.UUID) -> m.KnowledgeBase:
    kb = m.KnowledgeBase(
        tenant_id=tenant, name=f"Base {uuid.uuid4().hex[:6]}", embedding_model="nomic-embed-text"
    )
    db.add(kb)
    await db.flush()
    return kb


async def _doc(
    db: Any,
    tenant: uuid.UUID,
    kb: m.KnowledgeBase,
    ds: m.DataSource,
    uri: str,
    principals: list[str] | None,
    *,
    complete: bool = True,
    content_hash: str | None = None,
) -> None:
    metadata: dict[str, Any] = {"chunk_index": 0}
    if content_hash is not None:
        metadata["content_hash"] = content_hash
    db.add(
        m.KbChunk(
            tenant_id=tenant,
            kb_id=kb.id,
            content=uri,
            embedding=[0.0] * 768,
            source_uri=uri,
            data_source_id=ds.id,
            chunk_metadata=metadata,
        )
    )
    if principals is not None:
        db.add(
            m.KbDocumentAccess(
                tenant_id=tenant,
                kb_id=kb.id,
                data_source_id=ds.id,
                source_uri=uri,
                principals=principals,
                complete=complete,
            )
        )
    await db.flush()


async def _audit(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    action: str = "knowledge.source_access_changed",
) -> list[dict[str, Any]]:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.AuditEvent.resource)
            .where(m.AuditEvent.tenant_id == tenant, m.AuditEvent.action == action)
            .order_by(m.AuditEvent.seq)
        )
        return list(rows.scalars().all())


# ------------------------------------------------------------------ the switch


async def test_toggle_is_audited(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant)).id

    on = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"followSourceAccess": True}
    )
    assert on.status_code == 200, on.text
    assert on.json()["followSourceAccess"] is True
    # Sent again unchanged, and with other fields only: no event.
    again = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"followSourceAccess": True}
    )
    renamed = await _call(tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"name": "x"})
    assert again.status_code == 200 and renamed.status_code == 200
    off = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"followSourceAccess": False}
    )
    assert off.status_code == 200, off.text
    assert off.json()["followSourceAccess"] is False

    events = await _audit(app_session, tenant)
    assert events == [
        {"data_source_id": str(source_id), "from": False, "to": True},
        {"data_source_id": str(source_id), "from": True, "to": False},
    ]


async def _rows(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[tuple[str, list[str]]]:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.KbDocumentAccess.source_uri, m.KbDocumentAccess.principals).where(
                m.KbDocumentAccess.tenant_id == tenant
            )
        )
        return [(uri, sorted(who)) for uri, who in rows.all()]


async def _visible(
    app_session: AppSessionFactory, tenant: uuid.UUID, kb_id: uuid.UUID
) -> list[str]:
    """What nobody in particular finds in the base: here, whoever the
    resolver names `EVERYONE`."""
    async with app_session(tenant) as db:
        condition = await source_access_condition(
            db, tenant_id=tenant, kb_ids={kb_id}, viewer=TENANT_ONLY
        )
        query = select(m.KbChunk.source_uri).where(
            m.KbChunk.tenant_id == tenant, m.KbChunk.kb_id == kb_id
        )
        if condition is not None:
            query = query.where(condition)
        return sorted((await db.execute(query)).scalars().all())


async def test_turned_off_and_on_again_a_document_waits_for_its_permissions(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    """Nothing keeps the lists current while the switch is off. Kept, they
    would come back on wider than the source by then: here the source took
    the document away from everyone in between."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _source(db, tenant, follow=True)
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, ds, "doc://a", [EVERYONE], content_hash="v1")
        source_id, kb_id = ds.id, kb.id
    assert await _rows(app_session, tenant) == [("doc://a", [EVERYONE])]
    assert await _visible(app_session, tenant, kb_id) == ["doc://a"]

    off = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"followSourceAccess": False}
    )
    assert off.status_code == 200, off.text
    assert await _rows(app_session, tenant) == []
    assert await _visible(app_session, tenant, kb_id) == ["doc://a"]

    # Meanwhile the source narrows the document to Anna alone.
    on = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"followSourceAccess": True}
    )
    assert on.status_code == 200, on.text
    assert await _rows(app_session, tenant) == []
    assert await _visible(app_session, tenant, kb_id) == []

    # The permission check reads the narrowed list: still hidden from everyone.
    async with app_session(tenant) as db:
        clock = await db.scalar(select(func.clock_timestamp()))
        source = await db.get(m.DataSource, source_id)
        assert source is not None
        await apply_access_sweep(
            db,
            source,
            AccessRead(
                started=clock,
                uris=["doc://a"],
                answered={"doc://a": (DocumentAccess(frozenset({"user:anna"}), True), "v1")},
            ),
        )
    assert await _rows(app_session, tenant) == [("doc://a", ["user:anna"])]
    assert await _visible(app_session, tenant, kb_id) == []
    events = await _audit(app_session, tenant)
    assert [e["to"] for e in events] == [False, True]


async def test_creating_a_source_whose_login_cannot_sign_in_is_refused_in_words(
    app_session: AppSessionFactory,
    resolver: _Resolver,
    queue: _Queue,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection waiting for re-authorisation (a certificate not verified
    yet, say) raises out of the connector's `validate`: a 400 that says what
    to do, not a 500."""

    async def refuse(self: Any, config: Any, auth: Any = None) -> ValidationResult:
        raise OAuthReauthRequired("connection needs re-authorisation")

    monkeypatch.setattr(_Connector, "validate", refuse)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb_id = (await _base(db, tenant)).id

    r = await _call(
        tenant,
        "POST",
        "/knowledge/sources",
        json={"connectorType": FOLLOWING_TYPE, "name": "sp", "config": {}, "kbId": str(kb_id)},
    )
    assert r.status_code == 400, r.text
    assert "cannot sign in" in r.json()["detail"]
    async with app_session(tenant) as db:
        assert (
            await db.scalar(select(m.DataSource.id).where(m.DataSource.tenant_id == tenant))
        ) is None


async def test_toggle_is_not_offered_for_a_connector_without_access_lists(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant, PLAIN_TYPE)).id

    catalog = await _call(tenant, "GET", "/knowledge/connectors")
    assert catalog.status_code == 200, catalog.text
    carries = {c["typeId"]: c["carriesAccess"] for c in catalog.json()}
    assert carries[FOLLOWING_TYPE] is True
    assert carries[PLAIN_TYPE] is False
    assert carries["website"] is False

    refused = await _call(
        tenant,
        "PATCH",
        f"/knowledge/sources/{source_id}",
        json={"followSourceAccess": True, "name": "renamed"},
    )
    assert refused.status_code == 400, refused.text
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, source_id)
        assert ds is not None
        # Refused before anything was applied.
        assert ds.follow_source_access is False and ds.name == PLAIN_TYPE
    assert await _audit(app_session, tenant) == []


async def test_turning_it_on_reads_the_permissions_of_what_the_source_holds(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    """A content sync skips content it already holds, so held documents would
    stay hidden until the nightly sweep: turning it on queues a sweep now. And
    a content sync per base, for content held without its version (ingested
    before 0.46.0), which no swept list may open: only its re-ingest can."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        held = await _source(db, tenant)
        empty = await _source(db, tenant)
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, held, "doc://a", None)
        held_id, empty_id, kb_id = held.id, empty.id, kb.id

    r = await _call(
        tenant, "PATCH", f"/knowledge/sources/{held_id}", json={"followSourceAccess": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["lastAccessSweepStatus"] == "queued"
    # Holding nothing yet, the first sync reads the permissions.
    r = await _call(
        tenant, "PATCH", f"/knowledge/sources/{empty_id}", json={"followSourceAccess": True}
    )
    assert r.status_code == 200, r.text
    assert r.json()["lastAccessSweepStatus"] is None

    async with app_session(tenant) as db:
        jobs = (
            (await db.execute(select(m.IngestionJob).where(m.IngestionJob.tenant_id == tenant)))
            .scalars()
            .all()
        )
    assert sorted(
        ((j.data_source_id, j.kb_id, j.status, j.stats) for j in jobs),
        key=lambda j: j[1] is not None,
    ) == [
        (held_id, None, "queued", {"kind": ACCESS_SWEEP_JOB}),
        (held_id, kb_id, "queued", {}),
    ]
    assert sorted(queue.enqueued) == sorted(j.id for j in jobs)
    # Both queued because the source started following access (run log).
    assert {j.trigger for j in jobs} == {"access_sweep"}


async def test_access_schedule_cron_round_trips(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant, follow=True)).id

    patched = await _call(
        tenant,
        "PATCH",
        f"/knowledge/sources/{source_id}",
        json={"accessScheduleCron": "30 2 * * *", "scheduleCron": "*/15 * * * *"},
    )
    assert patched.status_code == 200, patched.text
    listed = await _call(tenant, "GET", "/knowledge/sources")
    (row,) = listed.json()["items"]
    assert row["accessScheduleCron"] == "30 2 * * *"
    assert row["scheduleCron"] == "*/15 * * * *"
    cleared = await _call(
        tenant, "PATCH", f"/knowledge/sources/{source_id}", json={"accessScheduleCron": ""}
    )
    assert cleared.json()["accessScheduleCron"] is None


# ------------------------------------------- organisation-wide without sign-in

ORG_WIDE_CHANGED = "knowledge.source_org_wide_changed"


async def test_org_wide_switch_round_trips_and_is_audited_on_change_only(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant, follow=True)).id

    listed = await _call(tenant, "GET", "/knowledge/sources")
    (row,) = listed.json()["items"]
    assert row["orgWideWithoutSignIn"] is False

    path = f"/knowledge/sources/{source_id}"
    on = await _call(tenant, "PATCH", path, json={"orgWideWithoutSignIn": True})
    assert on.status_code == 200, on.text
    assert on.json()["orgWideWithoutSignIn"] is True
    again = await _call(tenant, "PATCH", path, json={"orgWideWithoutSignIn": True})
    renamed = await _call(tenant, "PATCH", path, json={"name": "x"})
    assert again.status_code == 200 and renamed.status_code == 200
    assert renamed.json()["orgWideWithoutSignIn"] is True
    off = await _call(tenant, "PATCH", path, json={"orgWideWithoutSignIn": False})
    assert off.status_code == 200, off.text
    assert off.json()["orgWideWithoutSignIn"] is False

    assert await _audit(app_session, tenant, ORG_WIDE_CHANGED) == [
        {"data_source_id": str(source_id), "from": False, "to": True},
        {"data_source_id": str(source_id), "from": True, "to": False},
    ]
    # Read-time only: no stored list is touched, nothing is queued, and the
    # follow switch's own event is not raised.
    assert queue.enqueued == []
    assert await _audit(app_session, tenant) == []


async def test_org_wide_switch_is_refused_for_a_connector_without_access_lists(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant, PLAIN_TYPE)).id

    refused = await _call(
        tenant,
        "PATCH",
        f"/knowledge/sources/{source_id}",
        json={"orgWideWithoutSignIn": True, "name": "renamed"},
    )
    assert refused.status_code == 400, refused.text
    assert "orgWideWithoutSignIn" in refused.text
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, source_id)
        assert ds is not None
        assert ds.org_wide_without_sign_in is False and ds.name == PLAIN_TYPE
    assert await _audit(app_session, tenant, ORG_WIDE_CHANGED) == []


async def test_org_wide_switch_needs_the_permission_to_edit_the_source(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        source_id = (await _source(db, tenant, follow=True)).id

    denied = await _call(
        tenant,
        "PATCH",
        f"/knowledge/sources/{source_id}",
        json={"orgWideWithoutSignIn": True},
        role="member",
    )
    assert denied.status_code == 403, denied.text
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, source_id)
        assert ds is not None and ds.org_wide_without_sign_in is False
    assert await _audit(app_session, tenant, ORG_WIDE_CHANGED) == []


async def test_the_org_wide_count_does_not_change_with_the_switch(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    """It counts which documents are shared with the whole organisation, not
    who sees them: with the switch off nobody in particular sees none of them,
    and the count stays."""
    resolver.strict = True
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb = await _base(db, tenant)
        off = await _source(db, tenant, follow=True)
        on = await _source(db, tenant, follow=True, org_wide=True)
        for ds in (off, on):
            await _doc(db, tenant, kb, ds, f"doc://{ds.id}/handbook", [EVERYONE])
            await _doc(db, tenant, kb, ds, f"doc://{ds.id}/memo", ["user:anna"])
        ids = {off.id: "off", on.id: "on"}
        off_id, kb_id = off.id, kb.id

    r = await _call(tenant, "GET", "/knowledge/sources")
    counts = {
        ids[uuid.UUID(row["id"])]: (
            row["accessReport"]["withAccess"],
            row["accessReport"]["orgWide"],
        )
        for row in r.json()["items"]
    }
    assert counts == {"off": (2, 1), "on": (2, 1)}
    visible = await _visible(app_session, tenant, kb_id)
    assert not any(uri.startswith(f"doc://{off_id}") for uri in visible)
    assert [uri for uri in visible if uri.endswith("handbook")] != []


# ------------------------------------------------------------------ the report


async def test_report_counts_hidden_reasons(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _source(db, tenant, follow=True)
        kb, other_kb = await _base(db, tenant), await _base(db, tenant)
        await _doc(db, tenant, kb, ds, "doc://handbook", [EVERYONE])
        # The same document in a second base is still one document.
        await _doc(db, tenant, other_kb, ds, "doc://handbook", [EVERYONE])
        await _doc(db, tenant, kb, ds, "doc://policy", ["user:x", EVERYONE])
        await _doc(db, tenant, kb, ds, "doc://memo", ["user:anna"])
        await _doc(db, tenant, kb, ds, "doc://partial", [EVERYONE], complete=False)
        ds.last_access_sweep_at = None
        old_sync = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            kb_id=kb.id,
            status="succeeded",
            stats={"ingested": 1, "access_gaps": {"site_group": 9}},
            updated_at=_AT - dt.timedelta(hours=2),
        )
        db.add(old_sync)
        await db.flush()
        sync = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            kb_id=kb.id,
            status="partial",
            stats={
                "ingested": 4,
                "access_missing": 2,
                "access_gaps": {"site_group": 3, "permission_read_failed": 1},
                "skipped_by_reason": {"too_large": 1},
            },
            updated_at=_AT - dt.timedelta(hours=1),
        )
        db.add(sync)
        await db.flush()
        # A sweep that failed later neither gives the reasons (it counted
        # only what it got to) nor shows as a sync in flight.
        sweep = m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            kb_id=None,
            status="failed",
            stats={"kind": ACCESS_SWEEP_JOB, "swept": 0, "error": "boom"},
            updated_at=_AT,
        )
        db.add(sweep)
        await db.flush()
        sync_id = sync.id

    r = await _call(tenant, "GET", "/knowledge/sources")
    assert r.status_code == 200, r.text
    (row,) = r.json()["items"]
    assert row["followSourceAccess"] is True
    assert row["accessReport"] == {
        "withAccess": 3,
        "orgWide": 2,
        "hiddenTotal": 1,
        "reasonsFrom": "sync",
        "reasonsAt": (_AT - dt.timedelta(hours=1)).isoformat(),
        "hidden": [
            {"reason": "site_group", "count": 3},
            {"reason": "access_missing", "count": 2},
            {"reason": "permission_read_failed", "count": 1},
        ],
    }
    assert row["lastSyncSkipped"] == {"too_large": 1}
    assert row["latestJobId"] == str(sync_id)
    assert row["latestJobStatus"] == "partial"
    assert row["lastAccessSweepStatus"] == "failed"


async def test_access_report_is_null_unless_the_source_carries_and_follows_access(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb = await _base(db, tenant)
        # Set in the database by hand: the switch itself refuses this.
        plain = await _source(db, tenant, PLAIN_TYPE, follow=True)
        off = await _source(db, tenant, follow=False)
        on = await _source(db, tenant, follow=True)
        for ds in (plain, off, on):
            await _doc(db, tenant, kb, ds, f"doc://{ds.id}", [EVERYONE])
        ids = {plain.id: "plain", off.id: "off", on.id: "on"}

    r = await _call(tenant, "GET", "/knowledge/sources")
    reports = {ids[uuid.UUID(row["id"])]: row["accessReport"] for row in r.json()["items"]}
    assert reports == {
        "plain": None,
        "off": None,
        "on": {
            "withAccess": 1,
            "orgWide": 1,
            "hiddenTotal": 0,
            "hidden": [],
            "reasonsFrom": None,
            "reasonsAt": None,
        },
    }


async def _job(
    db: Any, tenant: uuid.UUID, ds: m.DataSource, stats: dict[str, Any], hours_ago: int
) -> None:
    sweep = stats.get("kind") == ACCESS_SWEEP_JOB
    db.add(
        m.IngestionJob(
            tenant_id=tenant,
            data_source_id=ds.id,
            kb_id=None if sweep else (await _base(db, tenant)).id,
            status="succeeded",
            stats=stats,
            updated_at=_AT - dt.timedelta(hours=hours_ago),
        )
    )
    await db.flush()


async def test_an_incremental_sync_does_not_zero_the_hidden_total(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    """The total is the database's: a later sync that read nothing new (no
    gaps counted) leaves it standing, it only has no reasons to give."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _source(db, tenant, follow=True)
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, ds, "doc://open", [EVERYONE])
        await _doc(db, tenant, kb, ds, "doc://gap", [], complete=False)
        await _doc(db, tenant, kb, ds, "doc://partial", [EVERYONE], complete=False)
        # Held from before the source followed access: no stored list at all.
        await _doc(db, tenant, kb, ds, "doc://legacy", None)
        await _job(db, tenant, ds, {"ingested": 3, "access_gaps": {"site_group": 3}}, 2)
        await _job(db, tenant, ds, {"ingested": 0}, 1)

    r = await _call(tenant, "GET", "/knowledge/sources")
    report = r.json()["items"][0]["accessReport"]
    assert report["hiddenTotal"] == 3
    assert report["hidden"] == []
    assert report["reasonsFrom"] == "sync"
    assert report["reasonsAt"] == (_AT - dt.timedelta(hours=1)).isoformat()


async def test_a_newer_access_sweep_gives_the_reasons(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _source(db, tenant, follow=True)
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, ds, "doc://gap", [], complete=False)
        await _job(db, tenant, ds, {"ingested": 1, "access_gaps": {"site_group": 1}}, 3)
        await _job(
            db,
            tenant,
            ds,
            {
                "kind": ACCESS_SWEEP_JOB,
                "swept": 4,
                "hidden_missing": 1,
                "access_gaps": {"permission_read_failed": 2},
            },
            1,
        )

    r = await _call(tenant, "GET", "/knowledge/sources")
    report = r.json()["items"][0]["accessReport"]
    assert report["hiddenTotal"] == 1
    assert report["reasonsFrom"] == "sweep"
    assert report["reasonsAt"] == (_AT - dt.timedelta(hours=1)).isoformat()
    assert report["hidden"] == [
        {"reason": "permission_read_failed", "count": 2},
        {"reason": "access_missing", "count": 1},
    ]


async def test_an_access_sweep_records_the_connectors_access_gaps(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    """The sweep keeps what the connector could not read like a sync does, so
    its report can give the reasons once it is the newest run."""
    from oc8.knowledge.connectors.base import DocumentAccess
    from oc8.knowledge.ingest import apply_access_sweep, read_source_access

    class _Sweeping(_Connector):
        def __init__(self) -> None:
            super().__init__(FOLLOWING_TYPE, carries=True)
            self.auths: list[Any] = []
            self.sweep_access = self._read

        async def _read(self, config: Any, auth: Any, uris: list[str]) -> Any:
            self.auths.append(auth)
            yield uris[0], DocumentAccess(principals=frozenset({EVERYONE}), complete=True), None

        def access_gaps(self, auth: Any) -> dict[str, int]:
            assert auth is self.auths[0]  # the sweep's own context
            return {"site_group": 1, "zero": 0}

    contributions._catalogue[PLUGIN].connectors[FOLLOWING_TYPE] = _Sweeping()  # type: ignore[assignment]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _source(db, tenant, follow=True)
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, ds, "doc://a", [EVERYONE])
        ds_id = ds.id

    read = await read_source_access(tenant, ds_id)
    assert read.error is None
    assert read.gaps == {"site_group": 1}
    async with app_session(tenant) as db:
        ds = await db.get(m.DataSource, ds_id)
        report = await apply_access_sweep(db, ds, read)
    assert report.stats()["access_gaps"] == {"site_group": 1}


async def test_a_sync_stores_the_connectors_access_gaps(
    app_session: AppSessionFactory, resolver: _Resolver
) -> None:
    from oc8.knowledge.connectors.base import RawDocument
    from oc8.knowledge.ingest import run_source_sync

    class _Gapped(_Connector):
        def __init__(self) -> None:
            super().__init__(FOLLOWING_TYPE, carries=True)
            self.seen: list[Any] = []

        async def fetch(self, config: Any, cursor: Any, auth: Any = None) -> Any:
            self.seen.append(auth)
            if False:
                yield RawDocument("u", "t", "c", "text/plain", "h")

        def access_gaps(self, auth: Any) -> dict[str, int]:
            assert auth is self.seen[0]  # the sync's own context
            return {"site_group": 2, "not_a_count": "x", "zero": 0}  # type: ignore[dict-item]

    gapped = _Gapped()
    contributions._catalogue[PLUGIN].connectors[FOLLOWING_TYPE] = gapped  # type: ignore[assignment]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        following = await _source(db, tenant, follow=True)
        not_following = await _source(db, tenant, follow=False)
        kb = await _base(db, tenant)
        job = await run_source_sync(db, tenant_id=tenant, data_source=following, kb_id=kb.id)
        assert job.stats["access_gaps"] == {"site_group": 2}
        job = await run_source_sync(db, tenant_id=tenant, data_source=not_following, kb_id=kb.id)
        assert "access_gaps" not in job.stats


# ------------------------------------------------------------------ the hint


async def test_member_hint_flag(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    admin = await member(app_session, tenant, SUBJECT)
    async with app_session(tenant) as db:
        kb = await _base(db, tenant)
        ds = await _source(db, tenant, follow=True)
        await _doc(db, tenant, kb, ds, "doc://handbook", [EVERYONE])
        plain_kb = await _base(db, tenant)
        await _doc(db, tenant, plain_kb, await _source(db, tenant, PLAIN_TYPE), "doc://x", None)
        kb_id, plain_kb_id = kb.id, plain_kb.id

    without = await _call(tenant, "GET", f"/knowledge/bases/{kb_id}/chunks")
    assert without.status_code == 200, without.text
    assert without.json()["sourceAccessHint"] == {"plugin": PLUGIN, "connectProvider": CONNECT}
    # A base with no source that follows access has nothing to hint at.
    plain = await _call(tenant, "GET", f"/knowledge/bases/{plain_kb_id}/chunks")
    assert plain.json()["sourceAccessHint"] is None

    resolver.connected.add(admin)
    connected = await _call(tenant, "GET", f"/knowledge/bases/{kb_id}/chunks")
    assert connected.json()["sourceAccessHint"] is None


async def test_no_hint_for_a_caller_who_is_nobody_in_particular(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    # No member row for the operator: they view as nobody, and nobody is never
    # told to connect anything.
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, await _source(db, tenant, follow=True), "doc://a", [EVERYONE])
        kb_id = kb.id
    r = await _call(tenant, "GET", f"/knowledge/bases/{kb_id}/chunks")
    assert r.status_code == 200, r.text
    assert r.json()["sourceAccessHint"] is None


async def _assistant_with(
    app_session: AppSessionFactory, tenant: uuid.UUID, *, assistant: bool = True
) -> tuple[uuid.UUID, uuid.UUID]:
    """An agent whose base holds a source that follows access; (agent, base)."""
    async with app_session(tenant) as db:
        dept = m.Department(
            tenant_id=tenant, name=f"D {uuid.uuid4().hex[:6]}", frame={}, kind="assistant"
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant, department_id=dept.id, name="Agent", is_tenant_assistant=assistant
        )
        db.add(agent)
        await db.flush()
        kb = await _base(db, tenant)
        await _doc(db, tenant, kb, await _source(db, tenant, follow=True), "doc://a", [EVERYONE])
        db.add(
            m.KnowledgeGrant(
                tenant_id=tenant, kb_id=kb.id, grantee_type="agent", grantee_id=agent.id
            )
        )
        await db.flush()
        return agent.id, kb.id


async def test_a_plain_member_gets_the_hint_for_the_agent_they_chat_with(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    """The chat is where a member meets knowledge; the base's own page needs
    `knowledge:manage`, which a member does not hold."""
    tenant = uuid.uuid4()
    anna = await member(app_session, tenant, "anna")
    agent_id, kb_id = await _assistant_with(app_session, tenant)
    as_member = {"subject": "anna", "role": "member"}

    page = await _call(tenant, "GET", f"/knowledge/bases/{kb_id}/chunks", **as_member)
    assert page.status_code == 403

    r = await _call(tenant, "GET", f"/knowledge/agents/{agent_id}/access-hint", **as_member)
    assert r.status_code == 200, r.text
    assert r.json() == {"sourceAccessHint": {"plugin": PLUGIN, "connectProvider": CONNECT}}

    resolver.connected.add(anna)
    r = await _call(tenant, "GET", f"/knowledge/agents/{agent_id}/access-hint", **as_member)
    assert r.json() == {"sourceAccessHint": None}


async def test_no_agent_hint_for_an_agent_the_member_cannot_reach(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "anna")
    agent_id, _ = await _assistant_with(app_session, tenant, assistant=False)
    for target in (agent_id, uuid.uuid4()):
        r = await _call(
            tenant,
            "GET",
            f"/knowledge/agents/{target}/access-hint",
            subject="anna",
            role="member",
        )
        assert r.status_code == 404, r.text


async def test_no_agent_hint_without_a_following_source(
    app_session: AppSessionFactory, resolver: _Resolver, queue: _Queue
) -> None:
    tenant = uuid.uuid4()
    await member(app_session, tenant, "anna")
    agent_id, _ = await _assistant_with(app_session, tenant)
    async with app_session(tenant) as db:
        ds = (
            await db.execute(select(m.DataSource).where(m.DataSource.tenant_id == tenant))
        ).scalar_one()
        ds.follow_source_access = False
    r = await _call(
        tenant, "GET", f"/knowledge/agents/{agent_id}/access-hint", subject="anna", role="member"
    )
    assert r.json() == {"sourceAccessHint": None}


# ------------------------------------------------------------------ the certificate

_REPO_CAPAS = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture
def real_capas(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from oc8.config import get_settings

    monkeypatch.setenv("OC8_CAPAS_PATH", str(_REPO_CAPAS))
    monkeypatch.setenv("OC8_SECRET_KEK", base64.b64encode(bytes(range(32))).decode())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def test_public_certificate_is_shown_private_key_never(
    app_session: AppSessionFactory, real_capas: None
) -> None:
    from tests.plugins.microsoft365.test_setup_flow import (
        _install_and_enable,
        _ms365_app_credential,
        _submit,
    )

    posted: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "login.microsoftonline.com" in str(request.url):
            posted.append(dict(httpx.QueryParams(request.content.decode())))
            return httpx.Response(200, json={"access_token": "at1", "expires_in": 3600})
        return httpx.Response(200, json={"value": []})

    oauth_http.set_transport_override(httpx.MockTransport(handler))
    tenant = uuid.uuid4()
    try:
        plugin_id = await _install_and_enable(app_session, tenant)
        values = {
            "app": await _ms365_app_credential(app_session, tenant, client_secret=None),
            "auth_method": "certificate",
            "site_ids": "site1",
        }
        # Step 1: generate. The public half comes back to be uploaded.
        first = await _submit(plugin_id, tenant, values)
        assert first.status_code == 200, first.text
        login = first.json()["appLogin"]
        assert login["grantType"] == "client_certificate"
        assert login["status"] == "needs_reauth"
        assert "BEGIN CERTIFICATE" in login["certificatePem"]
        assert login["certificateThumbprint"] and login["certificateThumbprintS256"]
        assert login["certificateExpiresAt"]
        assert posted == []

        # Step 2: verify. Signing in with it is the proof.
        second = await _submit(plugin_id, tenant, values)
        assert second.status_code == 200, second.text
        assert second.json()["appLogin"]["status"] == "active"
        assert len(posted) == 1 and "client_assertion" in posted[0]

        listed = await _call(tenant, "GET", "/oauth/connections")
        assert listed.status_code == 200, listed.text
        async with app_session(tenant) as db:
            conn = (
                await db.execute(
                    select(m.OAuthConnection).where(m.OAuthConnection.tenant_id == tenant)
                )
            ).scalar_one()
            assert conn.refresh_secret_ref is not None
            private_key = await resolve_secret(db, tenant_id=tenant, ref=conn.refresh_secret_ref)
            assert "PRIVATE KEY" in private_key
            # The new source follows the source's permissions from the start.
            source = (
                await db.execute(select(m.DataSource).where(m.DataSource.tenant_id == tenant))
            ).scalar_one()
            assert source.follow_source_access is True
        key_body = "".join(line for line in private_key.splitlines() if "PRIVATE KEY" not in line)
        for response in (first, second, listed):
            assert "PRIVATE KEY" not in response.text
            assert key_body[:64] not in response.text
            assert key_body[-64:] not in response.text.replace("\\n", "")
    finally:
        oauth_http.set_transport_override(None)
