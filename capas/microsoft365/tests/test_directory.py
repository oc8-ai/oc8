"""The company's directory (directory.py) against a Microsoft Graph that is not there."""

from __future__ import annotations

import base64
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from oc8.capas.contributions import PluginContributions
from oc8.capas.discovery import find_plugin
from oc8.capas.i18n import translations_for
from oc8.capas.loader import import_entry_point
from oc8.config import get_settings
from oc8.directory.contract import DirectoryLogin, Person
from oc8.oauth import http as oauth_http
from oc8.world.own.contract import Busy, LoginRefused, ScopeMissing

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.asyncio

TID = "11111111-1111-4111-8111-111111111111"
SECRET = "GEHEIM-4711"


def token(tid: str | None = TID) -> str:
    said = base64.urlsafe_b64encode(json.dumps({"tid": tid}).encode()).decode().rstrip("=")
    return f"e30.{said}.sig"


def user(n: int, **fields: Any) -> dict[str, Any]:
    return {
        "id": f"AAAAAAAA-0000-4000-8000-{n:012}",
        "displayName": f"Person {n}",
        "department": "Sales",
        "jobTitle": "Lead",
        "mail": f"p{n}@acme.test",
        "userPrincipalName": f"p{n}@acme.test",
        "userType": "Member",
        "accountEnabled": True,
        "mobilePhone": SECRET,
        **fields,
    }


def subject(n: int) -> str:
    return f"{TID}:aaaaaaaa-0000-4000-8000-{n:012}"


class FakeUsers:
    def __init__(self) -> None:
        self.users: list[dict[str, Any]] = []
        self.size = 999
        self.requests: list[httpx.Request] = []
        self.next = "https://graph.microsoft.com/v1.0/users?$skiptoken="
        self.instead: Callable[[int], httpx.Response | None] = lambda _: None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlsplit(str(request.url))
        assert (url.netloc, url.path) == ("graph.microsoft.com", "/v1.0/users")
        assert request.headers["Authorization"] == f"Bearer {token()}"
        if (answer := self.instead(len(self.requests))) is not None:
            return answer
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        start = int(query.get("$skiptoken", 0))
        if not start:
            fields = "id,displayName,department,jobTitle,userType,accountEnabled"
            assert query == {"$select": fields, "$top": "999"}
        said: dict[str, Any] = {"value": self.users[start : start + self.size]}
        if start + self.size < len(self.users):
            said["@odata.nextLink"] = f"{self.next}{start + self.size}"
        return httpx.Response(200, json=said)


@pytest.fixture
def graph() -> Iterator[FakeUsers]:
    fake = FakeUsers()
    oauth_http.set_transport_override(httpx.MockTransport(fake))
    yield fake
    oauth_http.set_transport_override(None)


@pytest.fixture
def source() -> Any:
    contrib = PluginContributions("microsoft365")
    register: Any = import_entry_point(str(PLUGIN_ROOT), "directory:register")
    register(contrib)
    [(key, registered)] = contrib.directory_sources.items()
    assert (key, registered.credential_type) == ("microsoft", "ms365_app")
    return registered.source


async def _people(source: Any, access: str | None = None) -> list[Person]:
    login = DirectoryLogin(access_token=access or token())
    return [one async for one in source.people(login)]


async def test_a_person_and_nothing_else_of_them(graph: FakeUsers, source: Any) -> None:
    graph.users = [user(1), user(2, department=None, jobTitle=None)]
    found = await _people(source)
    assert found == [
        Person(subject(1), "Person 1", "Sales", "Lead"),
        Person(subject(2), "Person 2", None, None),
    ]
    assert SECRET not in str([vars(one) for one in found])
    assert "acme" not in str([vars(one) for one in found])
    assert "Person 1" not in repr(found) and "acme" not in repr(found)


async def test_guests_and_disabled_accounts_do_not_work_here(graph: FakeUsers, source: Any) -> None:
    graph.users = [
        user(1, userType="Guest"),
        user(2, accountEnabled=False),
        user(3, userType=None),
        user(4, accountEnabled=None),
        user(5, id=None),
        user(6, displayName=None),
        user(7),
    ]
    assert [one.name for one in await _people(source)] == ["Person 7"]


async def test_page_after_page(graph: FakeUsers, source: Any) -> None:
    graph.users, graph.size = [user(n) for n in range(5)], 2
    assert len(await _people(source)) == 5
    assert len(graph.requests) == 3


@pytest.mark.parametrize(
    "link",
    [
        "https://graph.microsoft.com.evil.example/v1.0/users?$skiptoken=",
        "http://graph.microsoft.com/v1.0/users?$skiptoken=",
        "https://graph.microsoft.com/beta/users?$skiptoken=",
    ],
)
async def test_the_token_goes_nowhere_else(graph: FakeUsers, source: Any, link: str) -> None:
    graph.users, graph.size, graph.next = [user(1), user(2)], 1, link
    with pytest.raises(Exception, match="elsewhere"):
        await _people(source)
    assert len(graph.requests) == 1


async def test_a_link_that_leads_back(graph: FakeUsers, source: Any) -> None:
    again = "https://graph.microsoft.com/v1.0/users?$skiptoken=1"
    graph.instead = lambda _: httpx.Response(200, json={"value": [], "@odata.nextLink": again})
    with pytest.raises(Exception, match="again"):
        await _people(source)


@pytest.mark.parametrize(
    ("status", "error"), [(403, ScopeMissing), (401, LoginRefused), (429, Busy), (500, Exception)]
)
async def test_a_refusal_says_nothing_of_what_was_written(
    graph: FakeUsers, source: Any, status: int, error: type[Exception]
) -> None:
    graph.users, graph.size = [user(1), user(2)], 1
    said = {"error": {"code": "Authorization_RequestDenied", "message": SECRET}}
    graph.instead = lambda n: (
        httpx.Response(status, json=said, headers={"Retry-After": "7"}) if n == 2 else None
    )
    with pytest.raises(error) as caught:
        await _people(source)
    assert SECRET not in str(caught.value)
    if isinstance(caught.value, Busy):
        assert caught.value.retry_after_s == 7


async def test_a_lesser_right_leaves_out_who_works_here(graph: FakeUsers, source: Any) -> None:
    """Else there would be nobody, and nobody would know why."""
    graph.users = [user(1, accountEnabled=None, userType=None), user(2, accountEnabled=None)]
    with pytest.raises(ScopeMissing):
        await _people(source)


async def test_a_token_that_does_not_say_of_which_company(graph: FakeUsers, source: Any) -> None:
    with pytest.raises(LoginRefused):
        await _people(source, token(None))
    assert graph.requests == []


async def test_nothing_of_it_stays_in_the_way_of_other_capas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another one has a package `own` too."""
    theirs = {"own", "connector", "directory"}

    def there() -> set[str]:
        return {name for name in sys.modules if name.partition(".")[0] in theirs}

    # As in a process that has not loaded it: what the tests before this one left behind
    # would count as somebody else's.
    for name in there():
        monkeypatch.delitem(sys.modules, name)
    import_entry_point(str(PLUGIN_ROOT), "directory:register")
    left = there()
    for name in left:
        del sys.modules[name]
    assert left == set()


async def test_the_form_says_in_german_what_to_grant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(PLUGIN_ROOT.parent))
    get_settings.cache_clear()
    found = find_plugin("microsoft365")
    monkeypatch.undo()
    get_settings.cache_clear()
    assert found is not None and found.manifest is not None
    said = found.manifest["setup"]["description"]
    german = translations_for(found.i18n, said).get("de", "")
    assert "User.Read.All" in said and "User.Read.All" in german
