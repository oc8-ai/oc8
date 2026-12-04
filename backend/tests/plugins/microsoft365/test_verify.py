"""The live access check for SharePoint: Graph is asked, with the person's own
delegated token, whether they can still open each file.

`prepare` finds the member's own active sign-in in the source app's tenant
and its token (None without one: nothing is checked); `readable` asks Graph.
200 is readable, 403/404 is not, anything else is no answer (core drops it).
Graph is faked with an httpx MockTransport; the connection lookup runs against the real database.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.oauth import http as oauth_http
from oc8.oauth.tokens import OAuthReauthRequired
from tests.conftest import AppSessionFactory
from tests.plugins.microsoft365.test_principals import (
    ALICE,
    BOB,
    OTHER_TID,
    TID,
    _evict,
    _jwt,
    _member,
    _org,
    _sign_in,
)

PLUGIN_ROOT = Path(__file__).resolve().parents[4] / "capas" / "microsoft365"

_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import connector.connector as connector_module  # noqa: E402
import connector.verify as verify_module  # noqa: E402
from connector.verify import MicrosoftAccessVerifier  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

GRAPH = "https://graph.microsoft.com/v1.0"


def _uri(item: str, drive: str = "d1") -> str:
    return f"{GRAPH}/drives/{drive}/items/{item}"


class _Auth:
    """The app login answers with a token naming the tenant; a person's
    sign-in with a token naming its connection."""

    app_connection: uuid.UUID | None = None
    calls: list[uuid.UUID | None] = []
    fail_personal = False
    fail_app = False

    def __init__(self, db: Any, *, tenant_id: uuid.UUID, connection_id: uuid.UUID | None) -> None:
        self.db = db
        self.connection_id = connection_id
        _Auth.calls.append(connection_id)

    async def token(self, scope: str | None = None) -> str:
        if self.connection_id == _Auth.app_connection:
            if _Auth.fail_app:
                raise RuntimeError("app certificate rejected")
            return _jwt({"tid": TID})
        if _Auth.fail_personal:
            # As the token store does on a refused refresh: mark, flush, raise.
            conn = await self.db.get(m.OAuthConnection, self.connection_id)
            conn.status = "needs_reauth"
            await self.db.flush()
            raise OAuthReauthRequired("refresh refused")
        return f"personal-{self.connection_id}"


class _Graph:
    def __init__(self) -> None:
        self.status: dict[str, int] = {}
        self.raise_for: set[str] = set()
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = request.url.path.rsplit("/", 1)[-1]
        if item in self.raise_for:
            raise httpx.ConnectError("unreachable", request=request)
        code = self.status.get(item, 200)
        return httpx.Response(code, json={"id": item} if code == 200 else {"error": {}})

    @property
    def tokens(self) -> set[str]:
        return {r.headers["authorization"] for r in self.requests}


@pytest.fixture
def graph(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Graph]:
    fake = _Graph()
    _Auth.calls = []
    _Auth.fail_personal = False
    _Auth.fail_app = False
    monkeypatch.setattr(verify_module, "SourceAuthContext", _Auth)
    oauth_http.set_transport_override(httpx.MockTransport(fake.handler))
    yield fake
    oauth_http.set_transport_override(None)


async def _check(db: Any, tenant: uuid.UUID, member: uuid.UUID, ds: Any, uris: list[str]) -> Any:
    """`prepare`, then `readable` when there is a check; None when there is none."""
    check = await MicrosoftAccessVerifier().prepare(
        db, tenant_id=tenant, member_id=member, data_source=ds
    )
    return None if check is None else await check.readable(uris)


async def _setup(db: Any, tenant: uuid.UUID) -> Any:
    ds = await _org(db, tenant)
    _Auth.app_connection = ds.oauth_connection_id
    return ds


async def test_verify_maps_status_codes(app_session: AppSessionFactory, graph: _Graph) -> None:
    graph.status = {"ok": 200, "gone": 404, "forbidden": 403, "throttled": 429, "busy": 503}
    graph.status["expired"] = 401
    graph.raise_for = {"offline"}
    items = ["ok", "gone", "forbidden", "throttled", "busy", "expired", "offline"]
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        conn = await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")

        got = await _check(
            db, tenant, alice.id, ds, [_uri(i) for i in items] + ["upload://not-ours"]
        )

    assert got == {_uri("ok"): True, _uri("gone"): False, _uri("forbidden"): False}
    # One request per file, no retries, nothing for a URI that is not ours.
    assert len(graph.requests) == len(items)
    assert graph.tokens == {f"Bearer personal-{conn.id}"}
    assert all(r.url.params["$select"] == "id" for r in graph.requests)


async def test_verify_uses_only_a_same_tenant_login(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        # Newer, but in another directory: never used.
        own = await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}", label="work")
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{ALICE}", label="guest")

        got = await _check(db, tenant, alice.id, ds, [_uri("ok")])

    assert got == {_uri("ok"): True}
    assert graph.tokens == {f"Bearer personal-{own.id}"}


async def test_a_foreign_tenant_login_alone_checks_nothing(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{OTHER_TID}:{ALICE}")

        got = await _check(db, tenant, alice.id, ds, [_uri("ok")])

    assert got is None
    assert graph.requests == []


async def test_another_members_connection_is_never_used(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        bob = await _member(db, tenant, "bob")
        await _sign_in(db, tenant, bob.id, f"{TID}:{BOB}")
        # A shared (ownerless) sign-in in the right tenant does not count either.
        await _sign_in(db, tenant, None, f"{TID}:{ALICE}", label="shared")

        got = await _check(db, tenant, alice.id, ds, [_uri("ok")])

    assert got is None
    assert graph.requests == []
    # Alice has no own sign-in: not even the app login was asked.
    assert _Auth.calls == []


async def test_a_refused_refresh_answers_nothing_and_keeps_needs_reauth(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        conn_id = (await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")).id
        _Auth.fail_personal = True

        # Inside a savepoint, as core runs it: the status must survive.
        async with db.begin_nested():
            check = await MicrosoftAccessVerifier().prepare(
                db, tenant_id=tenant, member_id=alice.id, data_source=ds
            )
        assert check is not None
        # No answer: core drops the hits and adds its note.
        assert await check.readable([_uri("ok")]) == {}
        # Read from the database, not the identity map.
        status = await db.scalar(
            select(m.OAuthConnection.status)
            .where(m.OAuthConnection.id == conn_id)
            .execution_options(populate_existing=True)
        )

        # The next answer: no usable own login, so no check at all.
        _Auth.calls = []
        again = await MicrosoftAccessVerifier().prepare(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )

    assert status == "needs_reauth"
    assert again is None
    assert _Auth.calls == []
    # Nothing falls back to the app token for a file.
    assert graph.requests == []


async def test_no_own_login_fetches_no_app_token(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    _Auth.fail_app = True
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")

        got = await MicrosoftAccessVerifier().prepare(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )

    assert got is None
    assert _Auth.calls == []
    assert graph.requests == []


def test_the_connector_registers_the_verifier() -> None:
    class _Contrib:
        def __init__(self) -> None:
            self.verifiers: list[Any] = []

        def add_connector(self, c: Any) -> None: ...

        def add_principal_resolver(self, r: Any) -> None: ...

        def add_access_verifier(self, v: Any) -> None:
            self.verifiers.append(v)

    contrib = _Contrib()
    connector_module.register(contrib)
    assert [type(v).__name__ for v in contrib.verifiers] == ["MicrosoftAccessVerifier"]
    assert contrib.verifiers[0].family == "microsoft365_files"


async def test_the_prepared_check_needs_no_database(
    app_session: AppSessionFactory, graph: _Graph
) -> None:
    # Core times only `readable` and may cancel it: it must not touch the session.
    graph.status = {"gone": 403}
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        ds = await _setup(db, tenant)
        alice = await _member(db, tenant, "alice")
        await _sign_in(db, tenant, alice.id, f"{TID}:{ALICE}")
        check = await MicrosoftAccessVerifier().prepare(
            db, tenant_id=tenant, member_id=alice.id, data_source=ds
        )
    assert check is not None
    got = await check.readable([_uri("ok"), _uri("gone")])
    assert got == {_uri("ok"): True, _uri("gone"): False}
