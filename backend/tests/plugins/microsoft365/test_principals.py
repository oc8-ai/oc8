"""Who a person is for a SharePoint source: the Microsoft principals retrieval
matches against each document's stored access list.

The person's Entra object id comes only from their own active Microsoft sign-in
in the source's tenant; their groups and user type come from Graph, read with
the source's own app login. Graph is faked with an httpx MockTransport; the
connection lookup runs against the real database.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8 import models as m
from oc8.oauth import http as oauth_http
from oc8.oauth.errors import OAuthReauthRequired
from tests.conftest import AppSessionFactory

PLUGIN_ROOT = Path(__file__).resolve().parents[4] / "capas" / "microsoft365"


def _evict() -> None:
    """Generic package names are shared by every plugin: evict on both sides
    of the import, so neither a sibling's copy answers it nor ours outlives it."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import connector.connector as connector_module  # noqa: E402
import connector.principals as principals_module  # noqa: E402
from connector.principals import MicrosoftPrincipalResolver  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

GRAPH = "https://graph.microsoft.com/v1.0"
TID = "11111111-1111-1111-1111-111111111111"
OTHER_TID = "22222222-2222-2222-2222-222222222222"
ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
BOB = "bbbbbbbb-0000-0000-0000-000000000002"
G1 = "99999999-0000-0000-0000-000000000001"
G2 = "99999999-0000-0000-0000-000000000002"
G3 = "99999999-0000-0000-0000-000000000003"
ROLE = "88888888-0000-0000-0000-000000000001"


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class _AppAuth:
    """The source's app (certificate) login: its token names the tenant."""

    tid = TID
    calls: list[uuid.UUID | None] = []

    def __init__(self, db: Any, *, tenant_id: uuid.UUID, connection_id: uuid.UUID | None) -> None:
        _AppAuth.calls.append(connection_id)

    async def token(self, scope: str | None = None) -> str:
        return _jwt({"tid": _AppAuth.tid})

    async def secret(self, ref: str) -> str:
        raise AssertionError(ref)

    async def credential(self, credential_id: str, field_key: str) -> str:
        raise AssertionError(credential_id)


class _Graph:
    """A fake Graph: users by oid, their memberships in pages."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.member_of: dict[str, list[list[dict[str, Any]]]] = {}
        self.fail: int | None = None
        #: When set, the first membership page links here instead of page 1.
        self.next_link: str | None = None
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None:
            return httpx.Response(self.fail, json={"error": {"code": "boom"}})
        url = request.url
        path = url.path.removeprefix("/v1.0")
        parts = path.strip("/").split("/")
        if parts[0] != "users":
            return httpx.Response(404, json={"error": {"code": "notFound"}})
        oid = parts[1]
        if oid not in self.users:
            return httpx.Response(404, json={"error": {"code": "Request_ResourceNotFound"}})
        if len(parts) == 2:
            return httpx.Response(200, json=self.users[oid])
        assert parts[2] == "transitiveMemberOf", path
        pages = self.member_of.get(oid, [[]])
        page = int(url.params.get("page", "0"))
        body: dict[str, Any] = {"value": pages[page]}
        if self.next_link is not None and page == 0:
            body["@odata.nextLink"] = self.next_link
        elif page + 1 < len(pages):
            body["@odata.nextLink"] = (
                f"{GRAPH}/users/{oid}/transitiveMemberOf?$select=id&page={page + 1}"
            )
        return httpx.Response(200, json=body)

    @property
    def paths(self) -> list[str]:
        return [r.url.path.removeprefix("/v1.0") for r in self.requests]


def _group(gid: str) -> dict[str, Any]:
    return {"@odata.type": "#microsoft.graph.group", "id": gid}


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Graph]:
    fake = _Graph()
    _AppAuth.tid = TID
    _AppAuth.calls = []
    monkeypatch.setattr(principals_module, "SourceAuthContext", _AppAuth)
    principals_module.clear_cache()
    oauth_http.set_transport_override(httpx.MockTransport(fake.handler))
    yield fake
    oauth_http.set_transport_override(None)
    principals_module.clear_cache()


async def _org(db: Any, tenant: uuid.UUID) -> m.DataSource:
    db.add(m.Organization(id=tenant, slug=f"t-{tenant.hex[:8]}", name="T"))
    await db.flush()
    app = m.OAuthConnection(
        tenant_id=tenant,
        provider="microsoft",
        account_label="app-client-id",
        access_secret_ref="a",
        status="active",
        client_source="tenant",
        grant_type="client_certificate",
        azure_tenant_id=TID,
    )
    db.add(app)
    await db.flush()
    ds = m.DataSource(
        tenant_id=tenant,
        connector_type="microsoft365_files",
        name="sharepoint",
        config={"driveIds": ["d1"]},
        connected=True,
        follow_source_access=True,
        oauth_connection_id=app.id,
    )
    db.add(ds)
    await db.flush()
    return ds


async def _member(db: Any, tenant: uuid.UUID, name: str) -> m.OrgMember:
    row = m.OrgMember(
        tenant_id=tenant, subject=f"{name}@acme.test", subject_uuid=uuid.uuid4(), display_name=name
    )
    db.add(row)
    await db.flush()
    return row


async def _sign_in(
    db: Any,
    tenant: uuid.UUID,
    owner: uuid.UUID | None,
    subject: str,
    *,
    label: str | None = None,
    status: str = "active",
    grant_type: str = "authorization_code",
) -> m.OAuthConnection:
    conn = m.OAuthConnection(
        tenant_id=tenant,
        provider="microsoft",
        account_label=label or f"{subject}@login",
        access_secret_ref=f"ref-{uuid.uuid4()}",
        status=status,
        client_source="tenant",
        grant_type=grant_type,
        owner_member_id=owner,
        provider_metadata={"subject": subject},
    )
    db.add(conn)
    await db.flush()
    return conn


def _resolver() -> MicrosoftPrincipalResolver:
    return MicrosoftPrincipalResolver()


async def test_member_with_a_connection_gets_user_groups_and_tenant(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}", f"ms:group:{G1}", f"ms:tenant:{TID}"}
    # The source's own app login reads Graph -- never the person's token.
    assert _AppAuth.calls and set(_AppAuth.calls) == {ds.oauth_connection_id}
    assert graph.requests[0].url.params["$select"] == "id,userType"


async def test_group_pages_are_followed_and_non_groups_skipped(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [
        [_group(G1), {"@odata.type": "#microsoft.graph.directoryRole", "id": ROLE}],
        [{"@odata.type": "#microsoft.graph.administrativeUnit", "id": G3}, _group(G2)],
    ]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}", f"ms:group:{G1}", f"ms:group:{G2}", f"ms:tenant:{TID}"}
    assert graph.paths.count(f"/users/{ALICE}/transitiveMemberOf") == 2


async def test_a_guest_gets_no_tenant_principal(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Guest"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}", f"ms:group:{G1}"}


async def test_a_user_without_a_user_type_gets_no_tenant_principal(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}"}


async def test_guest_connection_from_another_tenant_is_ignored(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # Alice's only Microsoft sign-in is in another directory: as far as this
    # source's tenant knows, she has no connection at all.
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{TID}"}
    assert graph.requests == []


async def test_the_connection_in_the_source_tenant_wins_among_several(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}", label="work")
        # Newer, but in a foreign directory.
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{BOB}", label="elsewhere")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}", f"ms:tenant:{TID}"}


async def test_an_uppercase_tenant_in_the_subject_still_matches(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    upper = "ABCDEF00-1111-1111-1111-111111111111"
    _AppAuth.tid = upper.lower()
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{upper}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:user:{ALICE}", f"ms:tenant:{upper.lower()}"}


async def test_an_uppercase_tenant_in_the_app_token_is_lowercased(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    upper = "ABCDEF00-1111-1111-1111-111111111111"
    _AppAuth.tid = upper
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{upper.lower()}"}


async def test_member_without_a_connection_gets_tenant_only(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        # Inactive sign-ins do not count.
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}", status="revoked", label="old")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}", status="needs_reauth", label="x")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{TID}"}
    assert graph.requests == []


async def test_another_members_connection_is_never_used(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[BOB] = {"id": BOB, "userType": "Member"}
    graph.member_of[BOB] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        bob = await _member(db, tenant, "bob")
        await _sign_in(db, tenant, bob.id, f"{TID}:{BOB}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{TID}"}
    assert graph.requests == []


async def test_shared_and_app_connections_are_ignored(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        # An organisation sign-in (an agent may be bound to it) with Alice's
        # identity, and an app login she owns: neither is her own sign-in.
        await _sign_in(db, tenant, None, f"{TID}:{ALICE}", label="shared")
        await _sign_in(
            db, tenant, alice.id, f"{TID}:{ALICE}", label="app", grant_type="client_credentials"
        )

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{TID}"}
    assert graph.requests == []


async def test_no_member_gets_tenant_only(app_session: AppSessionFactory, graph: _Graph) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=False
        )

    assert got == {f"ms:tenant:{TID}"}
    assert graph.requests == []


async def test_an_app_token_without_a_tenant_gives_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    _AppAuth.tid = "not-a-guid"
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=False
        )

    assert got == frozenset()


@pytest.mark.parametrize("status", [403, 429, 500, 503])
async def test_a_graph_error_gives_nothing(
    app_session: AppSessionFactory, graph: _Graph, status: int
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.fail = status
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )
        # Not remembered: the next call asks Graph again.
        graph.fail = None
        again = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == frozenset()
    assert again == {f"ms:user:{ALICE}", f"ms:tenant:{TID}"}


async def test_an_off_graph_next_link_gives_nothing_and_is_never_followed(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # The app token must never leave Graph, whatever a page links to.
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    graph.next_link = f"https://evil.test/v1.0/users/{ALICE}/transitiveMemberOf?page=1"
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == frozenset()
    assert graph.requests
    assert all(r.url.host == "graph.microsoft.com" for r in graph.requests)


async def test_a_deleted_directory_user_gives_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert got == frozenset()


async def test_an_offboarded_member_gets_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")
        alice.deleted_at = dt.datetime.now(tz=dt.UTC)
        await db.flush()

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )
        unknown = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=uuid.uuid4(), data_source=ds, verified_only=False
        )

    assert got == frozenset()
    assert unknown == frozenset()


async def test_principals_are_cached_for_ten_minutes(
    app_session: AppSessionFactory, graph: _Graph, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(principals_module, "_clock", lambda: now[0])
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        first = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )
        assert len(graph.requests) == 2

        # Within ten minutes: answered from the cache, even though Graph moved on.
        graph.member_of[ALICE] = [[_group(G2)]]
        now[0] += 599
        cached = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )
        assert cached == first
        assert len(graph.requests) == 2

        # After ten minutes: asked again.
        now[0] += 2
        fresh = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert first == {f"ms:user:{ALICE}", f"ms:group:{G1}", f"ms:tenant:{TID}"}
    assert fresh == {f"ms:user:{ALICE}", f"ms:group:{G2}", f"ms:tenant:{TID}"}
    assert len(graph.requests) == 4


async def test_a_disconnected_sign_in_stops_counting_at_once(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # The cache never outlives the person's own sign-in: the lookup runs on
    # every call, so a revoked connection drops the groups immediately.
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        conn = await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        first = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )
        conn.status = "revoked"
        await db.flush()
        after = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=False
        )

    assert f"ms:group:{G1}" in first
    assert after == {f"ms:tenant:{TID}"}


async def test_the_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(principals_module, "CACHE_MAX", 3)
    principals_module.clear_cache()
    for i in range(5):
        principals_module._cache_put(("k", i), frozenset({str(i)}))
    assert principals_module._cache_get(("k", 0)) is None
    assert principals_module._cache_get(("k", 4)) == {"4"}
    principals_module.clear_cache()


def test_the_plugin_registers_the_resolver() -> None:
    class _Contrib:
        def __init__(self) -> None:
            self.resolvers: list[Any] = []

        def add_connector(self, connector: Any) -> None:
            self.connector = connector

        def add_principal_resolver(self, resolver: Any) -> None:
            self.resolvers.append(resolver)

        def add_access_verifier(self, verifier: Any) -> None: ...

    contrib = _Contrib()
    connector_module.register(contrib)
    assert [r.family for r in contrib.resolvers] == [contrib.connector.type_id]


async def test_connect_hint_asks_a_member_without_an_own_sign_in_to_connect(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        # The organisation's app login and another member's sign-in are not hers.
        bob = await _member(db, tenant, "bob")
        await _sign_in(db, tenant, bob.id, f"{TID}:{BOB}")

        hint = await _resolver().connect_hint(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )
    assert hint == "microsoft"
    # Without any own sign-in the app token is not even fetched.
    assert _AppAuth.calls == []


async def test_connect_hint_counts_only_a_sign_in_in_the_sources_directory(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{ALICE}")
        foreign = await _resolver().connect_hint(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}", label="alice-home")
        home = await _resolver().connect_hint(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )
    assert foreign == "microsoft"
    assert home is None


async def test_a_login_that_cannot_sign_in_is_warned_about_once_without_a_traceback(
    app_session: AppSessionFactory,
    graph: _Graph,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every search over the source hits it: one short warning per source and
    ten minutes, the traceback only at debug level."""

    async def refuse(self: Any, scope: str | None = None) -> str:
        raise OAuthReauthRequired("certificate not verified")

    monkeypatch.setattr(_AppAuth, "token", refuse)
    now = [1000.0]
    monkeypatch.setattr(principals_module, "_clock", lambda: now[0])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        caplog.set_level(logging.DEBUG, logger="oc8.plugin.microsoft365.connector")
        for _ in range(3):
            got = await _resolver().principals_for(
                db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=False
            )
            assert got == frozenset()
        now[0] += principals_module.WARN_EVERY
        await _resolver().principals_for(
            db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=False
        )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert all(r.exc_info is None for r in warnings)
    assert "certificate not verified" in warnings[0].getMessage()
    debug = [r for r in caplog.records if r.levelno == logging.DEBUG and r.exc_info]
    assert len(debug) == 4


# --- verified_only: organisation-wide documents only for confirmed members ---


async def test_verified_only_gives_nobody_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=None, data_source=ds, verified_only=True
        )

    assert got == frozenset()
    assert graph.requests == []


async def test_verified_only_gives_a_member_without_own_sign_in_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # Without her own sign-in oc8 cannot tell Alice from a B2B guest.
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        bob = await _member(db, tenant, "bob")
        await _sign_in(db, tenant, bob.id, f"{TID}:{BOB}")
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{ALICE}", label="elsewhere")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=True
        )

    assert got == frozenset()
    assert graph.requests == []


async def test_verified_only_keeps_a_confirmed_member_whole(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=True
        )

    assert got == {f"ms:user:{ALICE}", f"ms:group:{G1}", f"ms:tenant:{TID}"}


async def test_verified_only_gives_a_signed_in_guest_no_tenant_principal(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    graph.users[ALICE] = {"id": ALICE, "userType": "Guest"}
    graph.member_of[ALICE] = [[_group(G1)]]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _resolver().principals_for(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds, verified_only=True
        )

    assert got == {f"ms:user:{ALICE}", f"ms:group:{G1}"}


async def test_the_cache_does_not_carry_one_mode_into_the_other(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # Only Graph's answer is cached; whether an unconfirmed person gets the
    # tenant principal is decided on every call.
    graph.users[ALICE] = {"id": ALICE, "userType": "Member"}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _org(db, tenant)
        alice = await _member(db, tenant, "alice")
        bob = await _member(db, tenant, "bob")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        calls = []
        for verified_only in (False, True, False):
            calls.append(
                (
                    await _resolver().principals_for(
                        db,
                        tenant_id=tenant,
                        member_id=alice.id,
                        data_source=ds,
                        verified_only=verified_only,
                    ),
                    await _resolver().principals_for(
                        db,
                        tenant_id=tenant,
                        member_id=bob.id,
                        data_source=ds,
                        verified_only=verified_only,
                    ),
                )
            )

    alice_all = {f"ms:user:{ALICE}", f"ms:tenant:{TID}"}
    assert calls == [
        (alice_all, {f"ms:tenant:{TID}"}),
        (alice_all, frozenset()),
        (alice_all, {f"ms:tenant:{TID}"}),
    ]
    # Graph was read once for Alice: the cache served both modes.
    assert graph.paths.count(f"/users/{ALICE}") == 1
