"""`/directory` through the real routes: who gets what, and that no answer says more."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.auth.provider import get_identity_provider
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers
from tests.directory.rows import Firm, firm

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

ADMIN = "admin@acme.test"
MAIL = "geheim@acme.test"
ENTRY = {"id", "name", "department", "jobTitle", "hidden", "source"}
NOTHING = (404, {"detail": {"code": "nothing_to_see"}})


async def _call(
    acme: Firm, method: str, path: str = "", *, role: str = "org_admin", **asked: Any
) -> Any:
    who = ADMIN if role == "org_admin" else f"{role}@acme.test"
    sent = asked.pop("headers", None) or headers(acme.tenant, who, role)
    async with api() as client:
        got = await client.request(method, f"/api/v1/directory{path}", headers=sent, **asked)
    assert got.headers["Cache-Control"] == "no-store"
    return got


async def _names(acme: Firm, **asked: Any) -> list[str]:
    got = await _call(acme, "GET", role="member", **asked)
    assert got.status_code == 200, got.text
    return [one["name"] for one in got.json()["items"]]


async def _add(acme: Firm, **typed: Any) -> dict[str, Any]:
    got = await _call(acme, "POST", "/entries", json=typed)
    assert got.status_code == 201, got.text
    return dict(got.json())


async def _audited(acme: Firm) -> list[m.AuditEvent]:
    async with acme.app_session(acme.tenant) as db:
        return list(await db.scalars(select(m.AuditEvent).order_by(m.AuditEvent.seq)))


async def test_a_member_is_told_three_things(acme: Firm) -> None:
    linked = await acme.member("Anna", MAIL)
    await acme.fetched("Anna Klein", member_id=linked, department="Sales")
    got = await _call(acme, "GET", role="member")
    assert got.status_code == 200
    body = got.json()
    assert body.keys() == {"items", "cursor"}
    [one] = body["items"]
    assert one.keys() == {"id", "name", "department", "jobTitle"}
    assert (one["name"], one["department"], one["jobTitle"]) == ("Anna Klein", "Sales", None)
    assert MAIL not in got.text and str(linked) not in got.text


async def test_who_may_not(acme: Firm) -> None:
    await acme.member("Anna")
    entry = await acme.entry("Ben")
    agent = get_identity_provider().mint(
        tenant_id=acme.tenant,
        subject=f"agent:{uuid.uuid4()}",
        role="org_admin",
        kind="agent",
        scopes=[f"run:{uuid.uuid4()}"],
    )
    nobody = headers(acme.tenant, "stranger@acme.test", "no_such_role")
    for sent in (nobody, {"Authorization": f"Bearer {agent}"}):
        got = await _call(acme, "GET", headers=sent)
        assert got.status_code == 403 and "Anna" not in got.text
    for method, path, body in (
        ("GET", "/settings", None),
        ("PUT", "/settings", {"enabled": False}),
        ("GET", "/entries", None),
        ("POST", "/entries", {"name": "Carl"}),
        ("PATCH", f"/entries/{entry}", {"hidden": True}),
        ("DELETE", f"/entries/{entry}", None),
    ):
        for sent in (headers(acme.tenant, "anna@acme.test"), nobody):
            got = await _call(acme, method, path, headers=sent, json=body)
            assert got.status_code == 403, (method, path)
    assert await _names(acme) == ["Anna", "Ben"]


async def test_somebody_of_another_organisation(acme: Firm, app_session: AppSessionFactory) -> None:
    entry = await acme.entry("Ben")
    member = await acme.member("Anna")
    other = await firm(app_session)
    for role in ("member", "org_admin"):
        assert "Ben" not in (await _call(other, "GET", role=role)).text
    assert (await _call(other, "GET", "/entries")).json() == {"items": [], "cursor": None}
    for method, body in (("PATCH", {"hidden": True}), ("DELETE", None)):
        theirs, none = [
            await _call(other, method, f"/entries/{id_}", json=body)
            for id_ in (entry, uuid.uuid4())
        ]
        assert (theirs.status_code, theirs.json()) == (none.status_code, none.json()) == NOTHING
    theirs, none = [
        await _call(other, "POST", "/entries", json={"name": "X", "memberId": str(id_)})
        for id_ in (member, uuid.uuid4())
    ]
    assert (theirs.status_code, theirs.content) == (422, none.content)
    assert await _names(acme) == ["Anna", "Ben"]


async def test_off_until_it_is_switched_on(app_session: AppSessionFactory) -> None:
    acme = await firm(app_session, on=False)
    await acme.member("Anna")
    for role in ("member", "org_admin"):
        got = await _call(acme, "GET", role=role)
        assert (got.status_code, got.json()) == NOTHING
    assert (await _call(acme, "GET", "/settings")).json() == {"enabled": False, "source": None}
    # It is filled before others see it.
    await _add(acme, name="Ben")
    assert (await _call(acme, "GET", role="member")).status_code == 404
    for _ in range(2):
        got = await _call(acme, "PUT", "/settings", json={"enabled": True})
        assert (got.status_code, got.json()) == (200, {"enabled": True, "source": None})
    assert await _names(acme) == ["Anna", "Ben"]
    assert (await _call(acme, "PUT", "/settings", json={"enabled": False})).status_code == 200
    assert (await _call(acme, "GET", role="member")).status_code == 404
    switched = [one for one in await _audited(acme) if one.category == "admin"]
    assert [one.resource["after"] for one in switched] == [
        {"directory": True},
        {"directory": False},
    ]


async def test_an_entry_from_typing_to_removing(acme: Firm) -> None:
    anna = await acme.member("Anna", MAIL)
    made = await _add(
        acme,
        name="  \x01An\u202ena \u200b  Klein ",
        department="Sales",
        jobTitle=" ",
        memberId=str(anna),
    )
    assert made == {
        "id": made["id"],
        "name": "Anna Klein",
        "department": "Sales",
        "jobTitle": None,
        "hidden": False,
        "source": "hand",
    }
    assert await acme.shown() == [("Anna Klein", "Sales", None)]
    path = f"/entries/{made['id']}"
    got = await _call(acme, "PATCH", path, json={"jobTitle": "Lead", "department": None})
    assert got.json() == {**made, "jobTitle": "Lead", "department": None}
    got = await _call(acme, "PATCH", path, json={"hidden": True})
    assert got.json()["hidden"] is True
    assert await _names(acme) == []
    listed = (await _call(acme, "GET", "/entries")).json()
    assert [one["id"] for one in listed["items"]] == [made["id"]]
    assert listed["items"][0].keys() == ENTRY
    assert (await _call(acme, "PATCH", path, json={})).status_code == 200
    assert (await _call(acme, "DELETE", path)).status_code == 204
    again = await _call(acme, "DELETE", path)
    assert (again.status_code, again.json()) == NOTHING
    # Hidden she stays, until she is shown again.
    assert await _names(acme) == []

    audited = [one for one in await _audited(acme) if one.category == "directory"]
    assert [(one.action, one.resource) for one in audited] == [
        ("directory.entry.added", {"entry_id": made["id"]}),
        (
            "directory.entry.changed",
            {"entry_id": made["id"], "fields": ["department", "job_title"]},
        ),
        ("directory.entry.changed", {"entry_id": made["id"], "fields": ["hidden"]}),
        ("directory.entry.removed", {"entry_id": made["id"]}),
    ]
    assert all(one.actor_id is not None for one in audited)
    assert MAIL not in json.dumps([one.resource for one in audited]).lower()


async def test_a_member_has_one_typed_entry(acme: Firm) -> None:
    anna, ben = str(await acme.member("Anna", MAIL)), str(await acme.member("Ben"))
    await acme.fetched("Anna Klein", member_id=uuid.UUID(anna))
    made = await _add(acme, name="Anna", memberId=anna)
    other = await _add(acme, name="Ben", memberId=ben)
    for method, path in (("POST", "/entries"), ("PATCH", f"/entries/{other['id']}")):
        got = await _call(acme, method, path, json={"name": "Carl", "memberId": anna})
        assert (got.status_code, got.json()) == (409, {"detail": {"code": "member_has_entry"}})
    # Their own again, and free once it is nobody's.
    for link in (anna, None):
        got = await _call(acme, "PATCH", f"/entries/{made['id']}", json={"memberId": link})
        assert (got.status_code, got.json()) == (200, made)
    got = await _call(acme, "PATCH", f"/entries/{other['id']}", json={"memberId": anna})
    assert got.status_code == 200
    listed = await _call(acme, "GET", "/entries")
    assert anna not in listed.text and MAIL not in listed.text


async def test_a_fetched_entry_can_only_be_hidden(acme: Firm) -> None:
    fetched = await acme.fetched("Ben", department="Sales")
    path = f"/entries/{fetched}"
    [told] = (await _call(acme, "GET", "/entries")).json()["items"]
    assert told.keys() == ENTRY and told["source"] == "fetched"
    for method, body in (("PATCH", {"name": "X"}), ("PATCH", {"memberId": None}), ("DELETE", None)):
        got = await _call(acme, method, path, json=body)
        assert (got.status_code, got.json()) == (409, {"detail": {"code": "fetched"}})
    for hidden, names in ((True, []), (False, ["Ben"])):
        got = await _call(acme, "PATCH", path, json={"hidden": hidden})
        assert (got.status_code, got.json()["hidden"]) == (200, hidden)
        assert await _names(acme) == names


async def test_one_that_only_hides_can_be_let_go(acme: Firm) -> None:
    """The typed entry went, and the person it hid is not shown by that."""
    anna = await acme.member("Anna", MAIL)
    await acme.entry("Zoe")
    typed = await _add(acme, name="Anna Klein", memberId=str(anna), hidden=True)
    assert typed["hidden"] is True
    assert (await _call(acme, "DELETE", f"/entries/{typed['id']}")).status_code == 204
    assert await _names(acme) == ["Zoe"]
    listed = (await _call(acme, "GET", "/entries")).json()["items"]
    assert [(one["name"], one["hidden"]) for one in listed] == [("Zoe", False), (None, True)]
    first = (await _call(acme, "GET", "/entries", params={"limit": 1})).json()
    rest = {"limit": 1, "cursor": first["cursor"]}
    second = (await _call(acme, "GET", "/entries", params=rest)).json()
    assert [*first["items"], *second["items"]] == listed and second["cursor"] is None
    path = f"/entries/{listed[1]['id']}"
    for method, body in (("PATCH", {"name": "X"}), ("DELETE", None)):
        assert (await _call(acme, method, path, json=body)).status_code == 409
    got = await _call(acme, "PATCH", path, json={"hidden": True})
    assert (got.status_code, got.json()) == (200, listed[1])
    got = await _call(acme, "PATCH", path, json={"hidden": False})
    assert (got.status_code, got.json()["hidden"]) == (200, False)
    assert await _names(acme) == ["Anna", "Zoe"]
    assert len((await _call(acme, "GET", "/entries")).json()["items"]) == 1
    assert (await _call(acme, "PATCH", path, json={"hidden": False})).status_code == 404


@pytest.mark.parametrize(
    "typed",
    [
        {},
        {"name": " "},
        {"name": None},
        {"name": "x" * 201},
        {"name": "a\0b"},
        {"name": "\u200b"},
        {"name": MAIL},
        {"name": "Anna", "department": "x" * 201},
        {"name": "Anna", "mail": MAIL},
        {"name": "Anna", "mail": None},
        {"name": "Anna", "source": "microsoft"},
        {"name": "Anna", "there": "1"},
    ],
)
async def test_what_cannot_be_typed(acme: Firm, typed: dict[str, Any]) -> None:
    assert (await _call(acme, "POST", "/entries", json=typed)).status_code == 422


@pytest.mark.parametrize("field", ["name", "department", "jobTitle"])
async def test_no_address_can_be_typed_where_all_see_it(acme: Firm, field: str) -> None:
    made = await _add(acme, name="Anna")
    typed = {"name": "Anna", field: f"ask {MAIL}"}
    for method, path in (("POST", "/entries"), ("PATCH", f"/entries/{made['id']}")):
        got = await _call(acme, method, path, json=typed)
        assert got.status_code == 422
        assert [one["loc"] for one in got.json()["detail"]] == [["body", field]]


async def test_a_member_who_was_removed_cannot_be_linked(acme: Firm) -> None:
    gone = await acme.member("Anna", deleted_at=dt.datetime.now(dt.UTC))
    made = await _add(acme, name="Anna")
    typed = {"name": "Anna", "memberId": str(gone)}
    for method, path in (("POST", "/entries"), ("PATCH", f"/entries/{made['id']}")):
        got = await _call(acme, method, path, json=typed)
        assert (got.status_code, got.json()) == (422, {"detail": {"code": "unknown_member"}})


async def test_searching_and_paging(acme: Firm) -> None:
    for name in ("Anna", "Ben", "Carl"):
        await acme.entry(name, department="50%")
    for path in ("", "/entries"):
        seen, cursor = list[str](), None
        for _ in range(3):
            params = {"q": "50%", "limit": 1, **({"cursor": cursor} if cursor else {})}
            got = (await _call(acme, "GET", path, params=params)).json()
            seen += [one["name"] for one in got["items"]]
            cursor = got["cursor"] or cursor
        assert (seen, got["cursor"]) == (["Anna", "Ben", "Carl"], None)
        got = await _call(acme, "GET", path, params={"q": "5_"})
        assert got.json() == {"items": [], "cursor": None}
        got = await _call(acme, "GET", path, params={"q": "other", "cursor": cursor})
        assert (got.status_code, got.json()) == (422, {"detail": {"code": "bad_cursor"}})
        for wrong in ({"q": "a\0"}, {"q": "x" * 201}, {"limit": 0}, {"limit": 201}):
            assert (await _call(acme, "GET", path, params=wrong)).status_code == 422


async def test_only_the_hidden_people(acme: Firm) -> None:
    """To look at them again, however many others there are."""
    member = await acme.member("Gone", MAIL)
    for name in ("Anna", "Ben", "Carl", "Dora"):
        await acme.entry(name, department="Sales", hidden=name in ("Ben", "Dora"))
    await acme.fetched("Eve", hidden=True)
    typed = await _add(acme, name="Gone", memberId=str(member), hidden=True)
    assert (await _call(acme, "DELETE", f"/entries/{typed['id']}")).status_code == 204

    async def pages(**asked: Any) -> list[str | None]:
        seen, cursor = list[str | None](), None
        while True:
            params = {"limit": 1, **asked, **({"cursor": cursor} if cursor else {})}
            got = (await _call(acme, "GET", "/entries", params=params)).json()
            seen += [one["name"] for one in got["items"]]
            cursor = got["cursor"]
            if cursor is None:
                return seen

    everybody = ["Anna", "Ben", "Carl", "Dora", "Eve", None]
    # Last those of whom no entry is left.
    assert await pages(hidden=True) == ["Ben", "Dora", "Eve", None]
    assert await pages(hidden=False) == ["Anna", "Carl"]
    assert await pages() == everybody
    assert await pages(hidden=True, q="sales") == ["Ben", "Dora"]
    # A cursor goes on with the question it came from.
    first = (await _call(acme, "GET", "/entries", params={"limit": 1, "hidden": True})).json()
    for other in ({}, {"hidden": False}):
        params = {"cursor": first["cursor"], **other}
        got = await _call(acme, "GET", "/entries", params=params)
        assert (got.status_code, got.json()) == (422, {"detail": {"code": "bad_cursor"}})
    assert (await _call(acme, "GET", "/entries", params={"hidden": "x"})).status_code == 422


async def test_a_member_cannot_ask_for_the_hidden(acme: Firm) -> None:
    await acme.entry("Anna")
    await acme.entry("Ben", hidden=True)
    params = {"hidden": True}
    got = await _call(acme, "GET", "/entries", role="member", params=params)
    assert got.status_code == 403 and "Ben" not in got.text
    # Their own list does not know the word, whoever asks.
    for role in ("member", "org_admin"):
        plain, asked = [
            await _call(acme, "GET", role=role, **one) for one in ({}, {"params": params})
        ]
        assert asked.content == plain.content and asked.status_code == 200
    paths = create_app().openapi()["paths"]
    known = {
        path: {
            one["name"]
            for one in paths[f"/api/v1/directory{path}"]["get"]["parameters"]
            if one["in"] == "query"
        }
        for path in ("", "/entries")
    }
    assert known == {"": {"q", "cursor", "limit"}, "/entries": {"q", "cursor", "limit", "hidden"}}
