"""SharePoint permissions as access lists (spec §3 and the calls made after it).

Every Graph and SharePoint REST call is faked with an httpx MockTransport; the
shapes follow Microsoft's documented `permission` and `sharePointIdentitySet`
resources and SharePoint REST's `sitegroups/getbyid(n)/users` answer.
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

from oc8.knowledge.connectors.base import DocumentAccess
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

from connector.access import (  # noqa: E402
    PERMISSION_READ_FAILED,
    SITE_GROUP,
    SITE_USER_WITHOUT_ID,
    AccessRun,
    tenant_of_token,
)

sys.path.remove(str(PLUGIN_ROOT))
_evict()

pytestmark = pytest.mark.asyncio

TID = "11111111-1111-1111-1111-111111111111"
ALICE = "aaaaaaaa-0000-0000-0000-000000000001"
BOB = "bbbbbbbb-0000-0000-0000-000000000002"
TEAM = "cccccccc-0000-0000-0000-000000000003"
SEC = "dddddddd-0000-0000-0000-000000000004"
SITE = "https://contoso.sharepoint.com/sites/team"
GRAPH = "https://graph.microsoft.com/v1.0"
URI = f"{GRAPH}/drives/d1/items/i1"


def _jwt(claims: dict[str, Any]) -> str:
    def part(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.sig"


class FakeAuth:
    """Graph token carries the tenant id; any other scope gets a token naming it."""

    def __init__(self) -> None:
        self.scopes: list[str | None] = []

    async def token(self, scope: str | None = None) -> str:
        self.scopes.append(scope)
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


def _permissions(*perms: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"value": list(perms)})


def _site_user(login: str) -> dict[str, Any]:
    return {"grantedToV2": {"siteUser": {"id": "7", "displayName": "x", "loginName": login}}}


async def _access(auth: FakeAuth | None = None) -> tuple[DocumentAccess, AccessRun]:
    # The run holds its auth weakly: the caller keeps it alive, as core does.
    auth = auth or FakeAuth()
    run = AccessRun(auth)
    access = await run.access(drive_id="d1", item_id="i1", source_uri=URI)
    return access, run


async def test_tenant_comes_from_the_app_token() -> None:
    assert tenant_of_token(_jwt({"tid": TID})) == TID
    assert tenant_of_token("not-a-jwt") is None


async def test_site_group_members_become_principals(graph: Any) -> None:
    auth = FakeAuth()
    sp_tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(f"{GRAPH}/drives/d1/items/") and url.endswith("/permissions"):
            return _permissions(
                {"id": "p1", "roles": ["read"], "grantedToV2": {"siteGroup": {"id": "5"}}}
            )
        if url.startswith(f"{GRAPH}/drives/d1?"):
            return httpx.Response(200, json={"id": "d1", "sharePointIds": {"siteUrl": SITE}})
        if url == f"{SITE}/_api/web/sitegroups/getbyid(5)/users":
            sp_tokens.append(request.headers.get("authorization"))
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"PrincipalType": 1, "LoginName": "i:0#.f|membership|alice@contoso.com"},
                        {
                            "PrincipalType": 4,
                            "LoginName": f"c:0o.c|federateddirectoryclaimprovider|{TEAM}",
                        },
                        {"PrincipalType": 4, "LoginName": f"c:0t.c|tenant|{SEC}"},
                    ]
                },
            )
        if url.startswith(f"{GRAPH}/users/alice@contoso.com"):
            return httpx.Response(200, json={"id": ALICE})
        return httpx.Response(404, json={"error": {"code": "itemNotFound"}})

    calls = graph(handler)
    run = AccessRun(auth)
    first = await run.access(drive_id="d1", item_id="i1", source_uri=URI)
    second = await run.access(drive_id="d1", item_id="i2", source_uri=f"{GRAPH}/drives/d1/items/i2")

    expected = frozenset({f"ms:user:{ALICE}", f"ms:group:{TEAM}", f"ms:group:{SEC}"})
    assert first == second == DocumentAccess(expected, complete=True)
    # SharePoint REST with a token for the site's own host, never the Graph one.
    assert sp_tokens == ["Bearer token-for:https://contoso.sharepoint.com/.default"]
    # The group and the person are resolved once per run.
    assert sum("/_api/web/sitegroups/" in c for c in calls) == 1
    assert sum("/users/" in c for c in calls) == 1
    assert run.report() == {}


async def test_a_site_group_that_cannot_be_read_hides_the_document(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/permissions"):
            return _permissions(
                {"grantedToV2": {"group": {"id": TEAM}}},
                {"grantedToV2": {"siteGroup": {"id": "3"}}},
            )
        if url.startswith(f"{GRAPH}/drives/d1?"):
            return httpx.Response(200, json={"sharePointIds": {"siteUrl": SITE}})
        return httpx.Response(401, json={"error": "invalid_token"})

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:group:{TEAM}"}), complete=False)
    assert run.report() == {SITE_GROUP: 1}


async def test_a_nested_sharepoint_group_stays_unresolved(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/permissions"):
            return _permissions({"grantedToV2": {"siteGroup": {"id": "3"}}})
        if url.startswith(f"{GRAPH}/drives/d1?"):
            return httpx.Response(200, json={"sharePointIds": {"siteUrl": SITE}})
        return httpx.Response(
            200, json={"value": [{"PrincipalType": 8, "LoginName": "Team Owners"}]}
        )

    graph(handler)
    access, run = await _access()
    assert access.complete is False
    assert run.report() == {SITE_GROUP: 1}


async def test_everyone_except_external_maps_to_tenant(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            _site_user(f"c:0-.f|rolemanager|spo-grid-all-users/{TID}"),
            _site_user("c:0(.s|true"),
        )

    graph(handler)
    access, _ = await _access()
    assert access == DocumentAccess(frozenset({f"ms:tenant:{TID}"}), complete=True)


async def test_the_tenant_principal_is_lowercase(graph: Any) -> None:
    upper = TID.upper().replace("1", "A")

    class UpperAuth(FakeAuth):
        async def token(self, scope: str | None = None) -> str:
            return _jwt({"tid": upper}) if scope is None else f"token-for:{scope}"

    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            _site_user(f"c:0-.f|rolemanager|spo-grid-all-users/{upper.lower()}"),
            _site_user("c:0(.s|true"),
        )

    graph(handler)
    access, _ = await _access(UpperAuth())
    assert access == DocumentAccess(frozenset({f"ms:tenant:{upper.lower()}"}), complete=True)


async def test_the_system_account_is_no_person(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {"grantedToV2": {"user": {"id": ALICE}}},
            _site_user("SHAREPOINT\\system"),
        )

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)
    assert run.report() == {}


async def test_an_app_beside_an_unmappable_person_still_counts_the_person(graph: Any) -> None:
    """The app/device branch applies only to an identity with no person key."""

    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {"grantedToV2": {"user": {"id": ALICE}}},
            {"grantedToV2": {"user": {"displayName": "no id"}, "application": {"id": "app"}}},
        )

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=False)
    assert run.report() == {"other": 1}


async def test_a_site_group_next_link_must_stay_https_on_its_host(graph: Any) -> None:
    in_the_clear: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/permissions"):
            return _permissions({"grantedToV2": {"siteGroup": {"id": "3"}}})
        if url.startswith(f"{GRAPH}/drives/d1?"):
            return httpx.Response(200, json={"sharePointIds": {"siteUrl": SITE}})
        if url.startswith("http://"):
            in_the_clear.append(url)
            return httpx.Response(200, json={"value": []})
        return httpx.Response(
            200,
            json={
                "value": [{"PrincipalType": 4, "LoginName": f"c:0t.c|tenant|{SEC}"}],
                "odata.nextLink": "http://contoso.sharepoint.com/sites/team/_api/next",
            },
        )

    graph(handler)
    access, run = await _access()
    assert in_the_clear == []
    assert access == DocumentAccess(frozenset(), complete=False)
    assert run.report() == {SITE_GROUP: 1}


async def test_everyone_of_another_tenant_is_not_ours(graph: Any) -> None:
    other = "22222222-2222-2222-2222-222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(_site_user(f"c:0-.f|rolemanager|spo-grid-all-users/{other}"))

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset(), complete=False)
    assert run.report() == {SITE_USER_WITHOUT_ID: 1}


async def test_org_and_anonymous_links_are_ignored(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {"grantedToV2": {"user": {"id": ALICE}}, "roles": ["write"]},
            {"link": {"scope": "organization", "type": "view"}, "roles": ["read"]},
            {"link": {"scope": "anonymous", "type": "view"}, "roles": ["read"]},
        )

    graph(handler)
    access, _ = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)


async def test_a_specific_people_link_grants_its_people(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {
                "link": {"scope": "users", "type": "view"},
                "grantedToIdentitiesV2": [
                    {"user": {"id": ALICE}},
                    {"group": {"id": TEAM}},
                ],
            }
        )

    graph(handler)
    access, _ = await _access()
    assert access == DocumentAccess(
        frozenset({f"ms:user:{ALICE}", f"ms:group:{TEAM}"}), complete=True
    )


async def test_site_user_by_sign_in_name(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(f"{GRAPH}/users/bob@contoso.com"):
            return httpx.Response(200, json={"id": BOB})
        if str(request.url).endswith("/permissions"):
            return _permissions(_site_user("i:0#.f|membership|bob@contoso.com"))
        return httpx.Response(404)

    graph(handler)
    access, _ = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{BOB}"}), complete=True)


async def test_group_owners_claim_becomes_its_owners(graph: Any) -> None:
    """Every team site's Owners group holds `<group id>_o`: the group's owners,
    never the group. They are read from Graph (every page), once per run."""
    owners_page2 = f"{GRAPH}/groups/{TEAM}/owners?$select=id&$skiptoken=2"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/permissions"):
            return _permissions(
                _site_user(f"c:0o.c|federateddirectoryclaimprovider|{TEAM}_o"),
            )
        if url == owners_page2:
            return httpx.Response(
                200,
                json={
                    "value": [
                        {"@odata.type": "#microsoft.graph.user", "id": BOB},
                        # An app owning the group is no person.
                        {"@odata.type": "#microsoft.graph.servicePrincipal", "id": SEC},
                    ]
                },
            )
        if url.startswith(f"{GRAPH}/groups/{TEAM}/owners"):
            return httpx.Response(
                200,
                json={
                    "value": [{"@odata.type": "#microsoft.graph.user", "id": ALICE}],
                    "@odata.nextLink": owners_page2,
                },
            )
        return httpx.Response(404)

    calls = graph(handler)
    auth = FakeAuth()
    run = AccessRun(auth)
    for item in ("i1", "i2"):
        access = await run.access(
            drive_id="d1", item_id=item, source_uri=f"{GRAPH}/drives/d1/items/{item}"
        )
        assert access == DocumentAccess(
            frozenset({f"ms:user:{ALICE}", f"ms:user:{BOB}"}), complete=True
        )
    assert sum("/owners" in c for c in calls) == 2  # two pages, read once


async def test_group_owners_that_cannot_be_read_stay_unresolved(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/permissions"):
            return _permissions(
                {"grantedToV2": {"group": {"id": TEAM}}},
                _site_user(f"c:0o.c|federateddirectoryclaimprovider|{TEAM}_o"),
            )
        return httpx.Response(403, json={"error": {"code": "Authorization_RequestDenied"}})

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:group:{TEAM}"}), complete=False)
    assert run.report() == {SITE_USER_WITHOUT_ID: 1}


async def test_application_and_device_grants_are_ignored(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {"grantedToV2": {"user": {"id": ALICE}}},
            {"grantedToV2": {"application": {"id": "app-1", "displayName": "Backup"}}},
            {"grantedToV2": {"device": {"id": "dev-1"}}},
        )

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=True)
    assert run.report() == {}


async def test_an_unknown_link_scope_stays_unresolved(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(
            {"grantedToV2": {"user": {"id": ALICE}}},
            {"link": {"scope": "somethingNew", "type": "view"}},
        )

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:user:{ALICE}"}), complete=False)
    assert run.report() == {"other": 1}


async def test_unresolved_grant_makes_a_document_incomplete_unless_tenant_wide(
    graph: Any,
) -> None:
    perms: list[dict[str, Any]] = [
        {"grantedToV2": {"group": {"id": TEAM}}},
        # A Windows-claims login has no Entra id to map to.
        _site_user("i:0#.w|contoso\\legacy"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return _permissions(*perms)

    graph(handler)
    access, run = await _access()
    assert access == DocumentAccess(frozenset({f"ms:group:{TEAM}"}), complete=False)
    assert run.report() == {SITE_USER_WITHOUT_ID: 1}

    perms.append(_site_user(f"c:0-.f|rolemanager|spo-grid-all-users/{TID}"))
    access, run = await _access()
    assert access == DocumentAccess(
        frozenset({f"ms:group:{TEAM}", f"ms:tenant:{TID}"}), complete=True
    )
    assert run.report() == {}


async def test_a_failed_permission_read_hides_the_document_and_is_counted(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"code": "serviceNotAvailable"}})

    graph(handler)
    auth = FakeAuth()
    run = AccessRun(auth)
    for item in ("i1", "i1", "i2"):
        access = await run.access(
            drive_id="d1", item_id=item, source_uri=f"{GRAPH}/drives/d1/items/{item}"
        )
        assert access == DocumentAccess(frozenset(), complete=False)
    # Counted per document, not per read.
    assert run.report() == {PERMISSION_READ_FAILED: 2}


async def test_permissions_are_read_to_the_last_page(graph: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "page=2" in str(request.url):
            return _permissions({"grantedToV2": {"user": {"id": BOB}}})
        return httpx.Response(
            200,
            json={
                "value": [{"grantedToV2": {"user": {"id": ALICE}}}],
                "@odata.nextLink": f"{GRAPH}/drives/d1/items/i1/permissions?page=2",
            },
        )

    graph(handler)
    access, _ = await _access()
    assert access == DocumentAccess(
        frozenset({f"ms:user:{ALICE}", f"ms:user:{BOB}"}), complete=True
    )
