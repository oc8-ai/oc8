"""The company's directory for "who's who" (`oc8.directory.contract`): everybody with an
account that is on and no guest's, read with the organisation's app registration.

No e-mail address is asked for. It needs the application permission `User.Read.All`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Final

from connector.access import tenant_of_token
from own.graph import GRAPH, Graph, GraphFailed, text

from oc8.directory.contract import DirectoryLogin, Person
from oc8.oauth.http import get_client
from oc8.world.own.contract import LoginRefused, ScopeMissing

#: The most Graph gives on a page.
PAGE_SIZE: Final = 999
_FIELDS: Final = (
    "id",
    "displayName",
    "department",
    "jobTitle",
    "userType",
    "accountEnabled",
)


class Users:
    async def people(self, login: DirectoryLogin) -> AsyncIterator[Person]:
        company = tenant_of_token(login.access_token)
        if company is None:
            raise LoginRefused
        params = {"$select": ",".join(_FIELDS), "$top": str(PAGE_SIZE)}
        followed: set[str] = set()
        is_empty, is_open = True, False
        async with get_client() as client:
            graph = Graph(client, login.access_token)
            page = await graph.page(f"{GRAPH}/users", _FIELDS, params, size=PAGE_SIZE)
            while True:
                for item in page.items:
                    is_empty = False
                    is_open = is_open or item.get("accountEnabled") is not None
                    if (one := _person(item, company)) is not None:
                        yield one
                if page.link is None:
                    break
                if page.link in followed:
                    raise GraphFailed("a page comes again")
                followed.add(page.link)
                page = await graph.page(page.link, _FIELDS, size=PAGE_SIZE)
        if not is_empty and not is_open:
            # With a lesser right Graph names people, and leaves out whether they are on.
            raise ScopeMissing


def _person(item: dict[str, Any], company: str) -> Person | None:
    there, name = text(item.get("id")), text(item.get("displayName"))
    if not there or not name or item.get("accountEnabled") is not True:
        return None
    if item.get("userType") != "Member":
        return None
    return Person(
        # As the sign-in of a member names them (`oc8.oauth.tokens`).
        f"{company}:{there}".lower(),
        name,
        text(item.get("department")) or None,
        text(item.get("jobTitle")) or None,
    )


def register(contrib: Any) -> None:
    contrib.add_directory_source("microsoft", Users(), credential_type="ms365_app")
