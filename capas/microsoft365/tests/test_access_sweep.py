"""The nightly access sweep: every item's permissions read again.

Sharing changes are not in the drive delta (no `deltashowsharingchanges`
without `Sites.FullControl.All`), so the sweep reads `/permissions` for every
item it is asked about, whatever its content hash, with site groups and group
owners resolved fresh per sweep. Graph and SharePoint REST are faked with an
httpx MockTransport.
"""

from __future__ import annotations

import base64
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from oc8.knowledge.connectors.base import ConnectorError, DocumentAccess
from oc8.oauth import http as oauth_http

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Generic package names are shared by every plugin; see test_connector.py."""
    for _stale in [
        n
        for n in sys.modules
        if n in {"connector", "mcp_bridge", "events"}
        or n.startswith(("connector.", "mcp_bridge.", "events."))
    ]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

import connector.access as access_module  # noqa: E402
from connector.connector import Microsoft365FilesConnector  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio

GRAPH = "https://graph.microsoft.com/v1.0"
TID = "11111111-1111-1111-1111-111111111111"
ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
BOB = "bbbbbbbb-0000-0000-0000-000000000002"
SITE = "https://contoso.sharepoint.com/sites/team"
CONFIG = {"driveIds": ["d1"]}


def _uri(item: str, drive: str = "d1") -> str:
    return f"{GRAPH}/drives/{drive}/items/{item}"


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class FakeAuth:
    async def token(self, scope: str | None = None) -> str:
        return _jwt({"tid": TID}) if scope is None else f"token-for:{scope}"

    async def secret(self, ref: str) -> str:
        raise AssertionError(ref)

    async def credential(self, credential_id: str, field_key: str) -> str:
        raise AssertionError(credential_id)


@pytest.fixture
def graph() -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], list[str]]]:
    calls: list[str] = []

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> list[str]:
        def record(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return handler(request)

        oauth_http.set_transport_override(httpx.MockTransport(record))
        return calls

    yield install
    oauth_http.set_transport_override(None)


class _Tenant:
    """A drive `d1` whose items are all granted to site group 5."""

    def __init__(self, items: dict[str, str], members: list[str]) -> None:
        self.items = items  # item id -> quickXorHash
        self.members = members
        self.permissions: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = request.url.path
        if url.startswith(f"{GRAPH}/drives/d1?"):
            return httpx.Response(200, json={"id": "d1", "sharePointIds": {"siteUrl": SITE}})
        if path.startswith("/v1.0/drives/d1/items/"):
            item = path.split("/")[5]
            if item not in self.items:
                return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
            if path.endswith("/permissions"):
                perms = self.permissions.get(
                    item,
                    [
                        {
                            "id": "p",
                            "roles": ["read"],
                            "grantedToV2": {"siteGroup": {"id": "5"}},
                        }
                    ],
                )
                return httpx.Response(200, json={"value": perms})
            return httpx.Response(
                200,
                json={
                    "id": item,
                    "cTag": f"ctag-{item}",
                    "file": {
                        "mimeType": "text/plain",
                        "hashes": {"quickXorHash": self.items[item]},
                    },
                },
            )
        if url == f"{SITE}/_api/web/sitegroups/getbyid(5)/users":
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "LoginName": f"i:0#.f|membership|{who}@contoso.com",
                            "PrincipalType": 1,
                        }
                        for who in self.members
                    ]
                },
            )
        if path.startswith("/v1.0/users/"):
            who = path.split("/")[3].split("@")[0]
            return httpx.Response(200, json={"id": {"alice": ALICE, "bob": BOB}[who]})
        return httpx.Response(500, text=f"unexpected {url}")


async def _sweep(uris: list[str], auth: FakeAuth | None = None) -> dict[str, Any]:
    connector = Microsoft365FilesConnector()
    out: dict[str, Any] = {}
    async for uri, access, digest in connector.sweep_access(CONFIG, auth or FakeAuth(), uris):
        out[uri] = (access, digest)
    return out


async def test_sweep_resolves_each_site_group_once(graph: Any) -> None:
    tenant = _Tenant({"i1": "qx-1", "i2": "qx-2", "i3": "qx-3"}, ["alice"])
    calls = graph(tenant)

    out = await _sweep([_uri("i1"), _uri("i2"), _uri("i3")])

    expected = DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)
    assert out == {
        _uri("i1"): (expected, "qx:qx-1"),
        _uri("i2"): (expected, "qx:qx-2"),
        _uri("i3"): (expected, "qx:qx-3"),
    }
    group_reads = [c for c in calls if "sitegroups/getbyid(5)" in c]
    assert len(group_reads) == 1
    assert len([c for c in calls if c.endswith("/permissions")]) == 3


async def test_sweep_re_resolves_a_site_group_whose_members_changed(graph: Any) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice", "bob"])
    calls = graph(tenant)
    # One auth context for both sweeps: the cache must still not outlive one.
    auth = FakeAuth()

    first = await _sweep([_uri("i1")], auth)
    tenant.members = ["alice"]
    second = await _sweep([_uri("i1")], auth)

    assert first[_uri("i1")][0].principals == {f"ms:user:{ALICE}", f"ms:user:{BOB}"}
    assert second[_uri("i1")][0].principals == {f"ms:user:{ALICE}"}
    assert len([c for c in calls if "sitegroups/getbyid(5)" in c]) == 2


async def test_unchanged_content_still_rereads_permissions(graph: Any) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    calls = graph(tenant)
    auth = FakeAuth()

    await _sweep([_uri("i1")], auth)
    tenant.permissions["i1"] = [
        {"id": "p", "roles": ["read"], "grantedToV2": {"user": {"id": BOB}}}
    ]
    again = await _sweep([_uri("i1")], auth)

    assert again[_uri("i1")] == (
        DocumentAccess(frozenset({f"ms:user:{BOB}"}), complete=True),
        "qx:qx-1",
    )
    assert len([c for c in calls if c.endswith("/i1/permissions")]) == 2
    # Nothing is downloaded: the sweep reads metadata and permissions only.
    assert not any(c.endswith("/content") for c in calls)


async def test_sweep_leaves_out_what_it_cannot_answer_for(graph: Any) -> None:
    """Gone (404), on a drive the source does not configure, or not a Graph
    item URI: not yielded, so core hides it."""
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    calls = graph(tenant)

    out = await _sweep(
        [_uri("i1"), _uri("gone"), _uri("x", drive="other"), "https://example.com/doc"]
    )

    assert set(out) == {_uri("i1")}
    assert not any("/drives/other" in c or "example.com" in c for c in calls)


async def test_a_failed_permission_read_hides_the_item(graph: Any) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/permissions"):
            return httpx.Response(503, text="busy")
        return tenant(request)

    graph(handler)
    out = await _sweep([_uri("i1")])

    assert out[_uri("i1")] == (DocumentAccess(frozenset(), complete=False), "qx:qx-1")


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(access_module, "_sleep", fake_sleep)
    return slept


async def test_throttling_is_waited_out_as_retry_after_asks(graph: Any, waits: list[float]) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(503, headers={"Retry-After": "3"}),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/i1/permissions"):
            return next(answers, None) or tenant(request)
        return tenant(request)

    graph(handler)
    out = await _sweep([_uri("i1")])

    assert out[_uri("i1")][0].principals == {f"ms:user:{ALICE}"}
    assert waits == [7.0, 3.0]


async def test_persistent_throttling_fails_the_sweep_after_three_attempts(
    graph: Any, waits: list[float]
) -> None:
    """Not a fact about one item: hiding every document over it would be wrong."""
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    calls = graph(
        lambda request: (
            httpx.Response(429, headers={"Retry-After": "2"}, text="slow down")
            if request.url.path == "/v1.0/drives/d1/items/i1"
            else tenant(request)
        )
    )

    with pytest.raises(ConnectorError, match="429"):
        await _sweep([_uri("i1")])

    assert len([c for c in calls if c.startswith(f"{GRAPH}/drives/d1/items/i1?")]) == 3
    assert waits == [2.0, 2.0]


async def test_waiting_stops_at_the_total_cap(graph: Any, waits: list[float]) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    graph(
        lambda request: (
            httpx.Response(429, headers={"Retry-After": "3600"})
            if request.url.path == "/v1.0/drives/d1/items/i1"
            else tenant(request)
        )
    )

    with pytest.raises(ConnectorError):
        await _sweep([_uri("i1")])

    # The wait is capped at 30 s, and a second one would pass the 45 s total.
    assert waits == [30.0]


async def test_sweep_without_auth_is_a_connector_error() -> None:
    connector = Microsoft365FilesConnector()
    with pytest.raises(ConnectorError):
        async for _ in connector.sweep_access(CONFIG, None, [_uri("i1")]):
            pass


async def test_one_unreadable_item_does_not_stop_the_sweep(graph: Any) -> None:
    """A server error on one item's own read says nothing about the items
    after it: that item is not yielded (core hides it) and counted, and the
    sweep goes on, so the items sorted after it are still swept."""
    tenant = _Tenant({"i1": "qx-1", "i2": "qx-2", "i3": "qx-3"}, ["alice"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/drives/d1/items/i1":
            return httpx.Response(500, text="boom")
        if request.url.path == "/v1.0/drives/d1/items/i2":
            return httpx.Response(200, text="not json")
        return tenant(request)

    graph(handler)
    connector = Microsoft365FilesConnector()
    auth = FakeAuth()
    out = {
        uri: (access, digest)
        async for uri, access, digest in connector.sweep_access(
            CONFIG, auth, [_uri("i1"), _uri("i2"), _uri("i3")]
        )
    }

    assert set(out) == {_uri("i3")}
    assert connector.access_gaps(auth) == {"permission_read_failed": 2}


async def test_an_expired_token_fails_the_sweep(graph: Any) -> None:
    tenant = _Tenant({"i1": "qx-1"}, ["alice"])
    graph(
        lambda request: (
            httpx.Response(401, text="expired")
            if request.url.path == "/v1.0/drives/d1/items/i1"
            else tenant(request)
        )
    )

    with pytest.raises(ConnectorError, match="401"):
        await _sweep([_uri("i1")])
