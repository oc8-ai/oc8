"""`/world/own`: a member's own appointments and mails, through the real routes."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any, get_args
from unittest.mock import AsyncMock

import pytest

from oc8 import models as m
from oc8.auth.provider import get_identity_provider
from oc8.capas import contributions
from oc8.capas.contributions import PluginContributions
from oc8.db.session import bind_member
from oc8.world.own import read as own_read
from oc8.world.own.contract import OwnProblem
from tests.connections.helpers import api, headers, install
from tests.world.chart import NOW, Chart
from tests.world.own.feed import Feed
from tests.world.own.rows import entry, login, source
from tests.world.source import ADMIN
from tests.world.test_lent import _asker, _hanging

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

MAX = "max@kunde.example"
DAY = dt.timedelta(days=1)
WORLD = "/api/v1/world"
NOTHING = {"entries": [], "cursor": None}


async def _call(
    chart: Chart, method: str, path: str, who: str = "anna", role: str = "member", **asked: Any
) -> Any:
    async with api() as client:
        sent = {**headers(chart.acme.tenant, f"{who}@acme.test", role), **asked.pop("headers", {})}
        return await client.request(method, f"{WORLD}{path}", headers=sent, **asked)


async def _get(chart: Chart, path: str, who: str = "anna", **params: Any) -> Any:
    got = await _call(chart, "GET", path, who, params=params)
    assert got.status_code == 200, got.text
    return got.json()


async def _source(chart: Chart, owner: uuid.UUID, **fields: Any) -> m.WorldOwnSource:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        account = fields.setdefault("account", f"{owner}@acme.test")
        return await source(db, await login(db, chart.acme.tenant, owner, account), **fields)


async def _entry(chart: Chart, of: m.WorldOwnSource, *mails: str, **fields: Any) -> uuid.UUID:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return (await entry(db, of, *mails, **fields)).id


async def _row(chart: Chart, of: m.WorldOwnSource) -> m.WorldOwnSource:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await bind_member(db, of.member_id)
        return await db.get_one(m.WorldOwnSource, of.id)


# ------------------------------------------------------------------------- sources


async def test_a_source_is_told_with_its_connection(chart: Chart) -> None:
    anna = await chart.person("anna")
    async with api() as client:
        await install(client, headers(chart.acme.tenant, ADMIN, "org_admin"), "microsoft365")
    of = await _source(chart, anna, feed="mail", account="anna@acme.test", read_at=NOW)
    [told] = await _get(chart, "/own/sources")
    async with api() as client:
        sent = headers(chart.acme.tenant, "anna@acme.test")
        [mine] = (await client.get("/api/v1/connections/mine", headers=sent)).json()
    assert mine["integration"] and mine["id"] == str(of.oauth_connection_id)
    assert told == {
        "id": str(of.id),
        "feed": "mail",
        "account": "anna@acme.test",
        "state": "live",
        "problem": None,
        "connectionId": mine["id"],
        "integration": mine["integration"],
        "readAt": NOW.isoformat().replace("+00:00", "Z"),
    }


async def test_a_login_with_a_password_is_told_too(chart: Chart) -> None:
    async with api() as client:
        await install(client, headers(chart.acme.tenant, ADMIN, "org_admin"), "odoo_mcp")
    anna = await chart.person("anna")
    cred = await chart.acme.credential(owner=anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await source(db, await db.get_one(m.Credential, cred), feed="mail")
    [told] = await _get(chart, "/own/sources")
    assert (told["connectionId"], told["readAt"]) == (str(cred), None)
    assert told["integration"] == "odoo_mcp"


async def test_the_page_knows_every_problem(chart: Chart) -> None:
    anna = await chart.person("anna")
    of = await _source(chart, anna, state="paused")
    told = {}
    for problem in {*get_args(OwnProblem), "no_mailbox", "something new", None}:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, anna)
            (await db.get_one(m.WorldOwnSource, of.id)).problem = problem
        [one] = await _get(chart, "/own/sources")
        told[problem] = one["problem"]
    assert told == {
        "login_refused": "login_refused",
        "login_incomplete": "login_refused",
        "scope_missing": "scope_missing",
        "unreachable": "not_reachable",
        "no_answer": "not_reachable",
        "busy": "not_reachable",
        "no_mailbox": "no_mailbox",
        "no_service": "no_service",
        "not_enabled": "failed",
        "something new": "failed",
        None: None,
    }


async def test_on_and_off(chart: Chart) -> None:
    anna = await chart.person("anna")
    later = NOW + DAY
    for state, then in (
        ("offered", "filling"),
        ("off", "filling"),
        ("paused", "filling"),
        ("live", "live"),
        ("filling", "filling"),
    ):
        of = await _source(
            chart, anna, account=state, state=state, token={"at": 1}, next_at=later, read_at=NOW
        )
        await _entry(chart, of)
        got = await _call(chart, "POST", f"/own/sources/{of.id}/on")
        assert (got.status_code, got.json()["state"]) == (200, then)
        # Whether it is read now, as a look says it.
        assert got.json()["reading"] is (state not in ("live", "filling"))
        row = await _row(chart, of)
        # It goes on where it was, at once; one that runs is left alone.
        assert row.token == {"at": 1}
        assert row.next_at == (later if state in ("live", "filling") else None)
        got = await _call(chart, "POST", f"/own/sources/{of.id}/off")
        assert (got.status_code, got.json()["state"], got.json()["readAt"]) == (200, "off", None)
        assert (await _row(chart, of)).token is None
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, anna)
            row = await db.get_one(m.WorldOwnSource, of.id)
            row.state = "live"
        assert await _get(chart, "/own/entries") == NOTHING


async def test_a_look_is_for_ones_own_alone(chart: Chart) -> None:
    async with api() as client:
        await install(client, headers(chart.acme.tenant, ADMIN, "org_admin"), "microsoft365")
        contrib = PluginContributions("microsoft365")
        fits = {"provider": "microsoft", "when_looked_at": True}
        contrib.add_own_feed("teams", Feed(), **fits)
        contrib.add_own_feed("mail", Feed(), provider="microsoft")
        before = dict(contributions._catalogue)
        contributions.record(contrib)
    try:
        anna, ben = await chart.person("anna"), await chart.person("ben")
        later = dt.datetime.now(dt.UTC) + DAY
        theirs = {
            who: await _source(chart, who, feed="teams", next_at=later) for who in (anna, ben)
        }
        mails = await _source(chart, anna, account="mails", feed="mail", next_at=later)
        subject, provider = "anna@acme.test", get_identity_provider()

        async def due() -> set[uuid.UUID]:
            rows = [await _row(chart, of) for of in (*theirs.values(), mails)]
            return {row.id for row in rows if row.next_at is None}

        async with api() as client:
            for kind, status in (("agent", 403), ("plugin", 404)):
                token = provider.mint(
                    tenant_id=chart.acme.tenant, subject=subject, role="org_admin", kind=kind
                )
                sent = {"Authorization": f"Bearer {token}"}
                got = await client.post(f"{WORLD}/own/look", headers=sent)
                assert got.status_code == status, kind
            assert (await client.post(f"{WORLD}/own/look")).status_code in (401, 403)
        assert (await _call(chart, "POST", "/own/look", "nobody", "org_admin")).status_code == 404
        assert await due() == set()
        named = {"memberId": str(ben), "member_id": str(ben)}
        got = await _call(chart, "POST", "/own/look", params=named, json=named)
        assert (got.status_code, got.json()) == (200, {"reading": True})
        assert got.headers["Cache-Control"] == "no-store"
        assert await due() == {theirs[anna].id}
        # Of mails, which are read all the time, it says nothing.
        await chart.person("eva")
        assert (await _call(chart, "POST", "/own/look", "eva")).json() == {"reading": False}
    finally:
        contributions._catalogue.clear()
        contributions._catalogue.update(before)


async def test_a_source_of_somebody_else_is_none(chart: Chart) -> None:
    anna, ben = await chart.person("anna"), await chart.person("ben")
    of = await _source(chart, anna, state="paused", token={"at": 1})
    kept = await _entry(chart, of)
    assert ben
    unknown = uuid.uuid4()
    for who, role in (("ben", "member"), ("ben", "org_admin"), ("nobody", "org_admin")):
        for what in ("on", "off"):
            theirs, none = [
                await _call(chart, "POST", f"/own/sources/{id_}/{what}", who, role)
                for id_ in (of.id, unknown)
            ]
            assert (theirs.status_code, theirs.content) == (404, none.content)
            assert theirs.headers.items() == none.headers.items()
        got = await _call(chart, "GET", "/own/sources", who, role)
        assert (got.status_code, got.json()) == (200, [])
    row = await _row(chart, of)
    assert (row.state, row.token) == ("paused", {"at": 1})
    assert [one["id"] for one in (await _get(chart, "/own/entries"))["entries"]] == [str(kept)]


# ------------------------------------------------------------------------- entries


async def test_an_entry(chart: Chart) -> None:
    anna = await chart.person("anna", "contacts")
    firm = await chart.ref("Kunde")
    await chart.key(firm, "mail", MAX)
    of = await _source(chart, anna, account="anna@acme.test")
    id_ = await _entry(chart, of, MAX, place="Room 1", url="https://x.example/1")
    assert await _get(chart, "/own/entries") == {
        "entries": [
            {
                "id": str(id_),
                "kind": "appointment",
                "title": "Lunch",
                "startsAt": NOW.isoformat().replace("+00:00", "Z"),
                "endsAt": (NOW + DAY / 24).isoformat().replace("+00:00", "Z"),
                "allDay": False,
                "place": "Room 1",
                "outgoing": False,
                "url": "https://x.example/1",
                "account": "anna@acme.test",
                "people": [{"name": "max", "mail": MAX, "role": "with"}],
                "things": [{"refId": str(firm), "name": "Kunde", "kind": "company"}],
            }
        ],
        "cursor": None,
    }


async def test_a_chat_is_an_entry_of_its_own_kind(chart: Chart) -> None:
    of = await _source(chart, await chart.person("anna"))
    met = await _entry(chart, of, title="Lunch")
    talked = await _entry(chart, of, MAX, kind="chat", title="", ends_at=None)
    told = {}
    for kind in (None, "chat", "mail"):
        found = await _get(chart, "/own/entries", **({"kind": kind} if kind else {}))
        told[kind] = {(one["id"], one["kind"]) for one in found["entries"]}
    chat = (str(talked), "chat")
    assert told == {None: {(str(met), "appointment"), chat}, "chat": {chat}, "mail": set()}


async def test_nobody_can_name_another_member(chart: Chart) -> None:
    """An administrator neither. oc8 lets nobody act for somebody else; would a way to do
    so be added, it has to be refused here."""
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    await chart.acme.change(m.OrgMember, ben, all_departments=True)
    of = await _source(chart, anna)

    async def told(**asked: Any) -> list[tuple[int, bytes]]:
        found = []
        for path in ("/own/entries", "/own/sources", "/state"):
            for role in ("member", "org_admin"):
                got = await _call(chart, "GET", path, "ben", role, **asked)
                found.append((got.status_code, got.content))
        return found

    before = await told()
    await _entry(chart, of, MAX)
    for whose in (str(anna), "anna@acme.test"):
        names = ("member", "memberId", "member_id", "subject", "owner", "as", "on_behalf_of")
        as_headers = {f"x-{name.replace('_', '-')}": whose for name in names}
        assert await told(params=dict.fromkeys(names, whose), headers=as_headers) == before
    # What they ask for in vain counts as nothing for Anna's own session.
    whose = {"memberId": str(ben), "member_id": str(ben)}
    assert len((await _get(chart, "/own/entries", **whose))["entries"]) == 1


async def test_only_a_person_who_is_signed_in(chart: Chart) -> None:
    anna = await chart.person("anna")
    await _entry(chart, await _source(chart, anna))
    subject, provider = "anna@acme.test", get_identity_provider()

    async def told(client: Any, path: str, token: str | None) -> tuple[int, Any]:
        sent = {"Authorization": f"Bearer {token}"} if token else {}
        got = await client.get(f"{WORLD}{path}", headers=sent)
        return got.status_code, got.json()

    async with api() as client:
        for path, empty in (("/own/entries", NOTHING), ("/own/sources", [])):
            assert (await told(client, path, None))[0] in (401, 403)
            for kind, answer in (("agent", 403), ("plugin", 200)):
                token = provider.mint(
                    tenant_id=chart.acme.tenant, subject=subject, role="org_admin", kind=kind
                )
                status, body = await told(client, path, token)
                assert status == answer and (status == 403 or body == empty), kind
        # The menu goes by the same rule.
        for kind, own in (("operator", True), ("plugin", False)):
            token = provider.mint(
                tenant_id=chart.acme.tenant, subject=subject, role="org_admin", kind=kind
            )
            status, body = await told(client, "/state", token)
            assert (status, body["own"]) == (200, own), kind
        for path, empty in (("/own/entries", NOTHING), ("/own/sources", [])):
            # The same person elsewhere, and once they have left.
            other = provider.mint(tenant_id=uuid.uuid4(), subject=subject, role="member")
            assert await told(client, path, other) == (200, empty)
    await chart.acme.change(m.OrgMember, anna, deleted_at=NOW)
    assert await _get(chart, "/own/entries") == NOTHING
    assert await _get(chart, "/own/sources") == []


async def _all(chart: Chart, **asked: Any) -> list[str]:
    found: list[str] = []
    cursor: dict[str, Any] = {}
    for _ in range(20):
        page = await _get(chart, "/own/entries", **asked, **cursor)
        found += [one["title"] for one in page["entries"]]
        if page["cursor"] is None:
            return found
        assert len(page["entries"]) == asked["limit"]
        cursor = {"cursor": page["cursor"]}
    raise AssertionError("it never ends")


async def test_page_by_page_in_both_directions(chart: Chart) -> None:
    anna = await chart.person("anna")
    of = await _source(chart, anna)
    ids = {}
    # Several at one moment, so that the id has to decide.
    for n in range(7):
        ids[await _entry(chart, of, title=str(n), starts_at=NOW + (n // 3) * DAY)] = n
    soonest = [str(ids[id_]) for id_ in sorted(ids, key=lambda id_: (ids[id_] // 3, id_))]
    for limit in (1, 2, 3, 7):
        assert await _all(chart, limit=limit, order="asc") == soonest
        assert await _all(chart, limit=limit, order="desc") == soonest[::-1]
    assert await _all(chart, limit=2) == soonest[::-1]
    since = (NOW + DAY).isoformat()
    assert await _all(chart, limit=2, order="asc", since=since) == soonest[3:]
    assert (await _call(chart, "GET", "/own/entries", params={"order": "up"})).status_code == 422


async def test_a_cursor_is_for_one_person_and_one_question(chart: Chart) -> None:
    anna, ben = await chart.person("anna"), await chart.person("ben")
    for who in (anna, ben):
        of = await _source(chart, who)
        for n in range(3):
            await _entry(chart, of, title=f"{n}")
    asked = {"limit": 1, "order": "asc", "kind": "appointment"}
    cursor = (await _get(chart, "/own/entries", **asked))["cursor"]
    assert cursor

    async def answer(who: str, cursor: str, **other: Any) -> tuple[int, bytes]:
        params = {**asked, **other, "cursor": cursor}
        got = await _call(chart, "GET", "/own/entries", who, params=params)
        return got.status_code, got.content

    none = await answer("ben", "AAAA")
    assert none == (422, b'{"detail":{"code":"bad_cursor"}}')
    assert await answer("ben", cursor) == none
    changes = (
        {"order": "desc"},
        {"kind": "mail"},
        {"q": "x"},
        {"ref": str(uuid.uuid4())},
        {"since": NOW.isoformat()},
        {"until": NOW.isoformat()},
    )
    for other in changes:
        assert await answer("anna", cursor, **other) == none, other
    # How many a page has is no other question.
    assert (await answer("anna", cursor, limit=2))[0] == 200


async def test_what_is_asked_for(chart: Chart) -> None:
    anna = await chart.person("anna")
    of = await _source(chart, anna)
    await _entry(chart, of, MAX, title="Visit")
    await _entry(chart, of, title="Offer", kind="mail", ends_at=None)
    for asked, titles in (
        ({"kind": "mail"}, ["Offer"]),
        ({"kind": "appointment"}, ["Visit"]),
        ({"q": "kunde vis"}, ["Visit"]),
        ({"until": (NOW - DAY).isoformat()}, []),
    ):
        found = await _get(chart, "/own/entries", **asked)
        assert [one["title"] for one in found["entries"]] == titles, asked
    for wrong in (
        {"kind": "secret"},
        {"q": "a\0b"},
        {"q": "x" * 201},
        {"ref": "x"},
        {"limit": 0},
        {"limit": 51},
        {"since": "2026-12-27T00:00:00"},
        {"since": "0001-01-01T00:00:00+05:00"},
        {"until": "9999-12-31T23:59:59-05:00"},
    ):
        got = await _call(chart, "GET", "/own/entries", params=wrong)
        assert got.status_code == 422, wrong


async def test_an_all_day_one_goes_by_the_day_where_the_person_is(chart: Chart) -> None:
    anna = await chart.person("anna")
    midnight = NOW.replace(hour=0, minute=0, second=0)
    await _entry(
        chart, await _source(chart, anna), all_day=True, starts_at=midnight, ends_at=midnight + DAY
    )
    here = dt.timezone(dt.timedelta(hours=10))
    for days, found in ((0, 1), (1, 0), (-1, 0)):
        since = (midnight + days * DAY).replace(tzinfo=here)
        asked = {"since": since.isoformat(), "until": (since + DAY).isoformat()}
        assert len((await _get(chart, "/own/entries", **asked))["entries"]) == found, days


# ---------------------------------------------------------------- the map they see


async def test_the_things_are_those_the_person_sees(chart: Chart) -> None:
    """Not those an administrator could, nor a word that there is another."""
    anna, ben = await chart.person("anna"), await chart.person("ben", "contacts")
    firm = await chart.ref("Kunde")
    await chart.key(firm, "mail", MAX)
    for who in (anna, ben):
        await _entry(chart, await _source(chart, who), MAX)
    [hers] = (await _get(chart, "/own/entries"))["entries"]
    [his] = (await _get(chart, "/own/entries", "ben"))["entries"]
    assert hers["things"] == [] and [one["name"] for one in his["things"]] == ["Kunde"]
    for role in ("member", "org_admin"):
        told = [
            await _call(chart, "GET", "/own/entries", role=role, params={"ref": str(ref)})
            for ref in (firm, uuid.uuid4())
        ]
        assert told[0].status_code == 200 and told[0].json() == NOTHING
        assert told[0].content == told[1].content
        assert told[0].headers.items() == told[1].headers.items()
    assert len((await _get(chart, "/own/entries", "ben", ref=str(firm)))["entries"]) == 1


async def test_without_the_right_to_the_map_their_own_is_theirs(chart: Chart) -> None:
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    firm = await chart.ref("Kunde")
    await chart.key(firm, "mail", MAX)
    await chart.opens(firm)
    of = await _source(chart, anna)
    await _entry(chart, of, MAX)
    chart.bridge.calls.clear()
    chart.bridge.checks = 0

    async def told(path: str, **params: Any) -> Any:
        got = await _call(chart, "GET", path, role="without_rights", params=params)
        assert got.status_code == 200, got.text
        return got.json()

    assert (await _call(chart, "GET", "/things", role="without_rights")).status_code == 403
    [found] = (await told("/own/entries"))["entries"]
    assert found["title"] == "Lunch" and found["things"] == []
    assert await told("/own/entries", ref=str(firm)) == NOTHING
    assert [one["id"] for one in await told("/own/sources")] == [str(of.id)]
    assert await told("/state") == {"on": False, "mayCorrect": False, "kinds": [], "own": True}
    got = await _call(chart, "POST", f"/own/sources/{of.id}/off", role="without_rights")
    assert got.json()["state"] == "off"
    # Nor was a system asked about it.
    assert chart.bridge.calls == [] and chart.bridge.checks == 0
    [found] = (await _get(chart, "/own/entries"))["entries"] or [None]
    assert found is None


async def test_the_menu_knows_of_ones_own(chart: Chart) -> None:
    anna, ben = await chart.person("anna"), await chart.person("ben")
    assert (await _get(chart, "/state"))["own"] is False
    of = await _source(chart, anna)
    for state in ("offered", "filling", "live", "paused", "off"):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            await bind_member(db, anna)
            (await db.get_one(m.WorldOwnSource, of.id)).state = state
        assert (await _get(chart, "/state"))["own"] is (state not in ("offered", "off")), state
        assert ben and (await _get(chart, "/state", "ben"))["own"] is False


# ------------------------------------------------------------------------- limits


async def test_a_limit_of_its_own(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    """Three at once, beside the questions to the map."""
    for name in ("anna", "ben"):
        await _asker(chart, name)
    goes_on, inside = asyncio.Event(), asyncio.Semaphore(0)
    real = own_read.entries

    async def waits(*args: Any, **asked: Any) -> Any:
        inside.release()
        await goes_on.wait()
        return await real(*args, **asked)

    async def ask(client: Any, path: str, who: str = "anna", **params: Any) -> Any:
        sent = headers(chart.acme.tenant, f"{who}@acme.test")
        return await client.get(f"{WORLD}{path}", headers=sent, params=params)

    async with api() as client:
        async with _hanging(chart, client, 3):
            assert (await ask(client, "/search", q="klein")).status_code == 429
            assert (await ask(client, "/own/entries")).status_code == 200
        monkeypatch.setattr(own_read, "entries", waits)
        asked = [asyncio.ensure_future(ask(client, "/own/entries")) for _ in range(3)]
        for _ in asked:
            await asyncio.wait_for(inside.acquire(), 10)
        monkeypatch.setattr(own_read, "entries", real)
        busy = await ask(client, "/own/entries")
        assert (busy.status_code, busy.json()) == (429, {"detail": {"code": "too_many_queries"}})
        assert int(busy.headers["Retry-After"]) >= 1
        assert busy.headers["Cache-Control"] == "no-store"
        assert (await ask(client, "/own/sources")).status_code == 200
        assert (await ask(client, "/search", q="klein")).status_code == 200
        assert (await ask(client, "/own/entries", "ben")).status_code == 200
        goes_on.set()
        assert {one.status_code for one in await asyncio.gather(*asked)} == {200}
        assert (await ask(client, "/own/entries")).status_code == 200


async def test_no_answer_stays_in_a_cache(chart: Chart) -> None:
    await chart.person("anna", "contacts")
    firm = await chart.ref("Kunde")
    asked: list[tuple[str, str, str, int]] = [
        ("GET", "/own/sources", "member", 200),
        ("GET", "/own/entries", "member", 200),
        ("GET", "/own/entries?cursor=x", "member", 422),
        ("GET", "/own/entries?limit=x", "member", 422),
        ("POST", f"/own/sources/{uuid.uuid4()}/on", "member", 404),
        ("POST", "/own/entries", "member", 405),
        ("POST", "/own/look", "member", 200),
        ("GET", "/own/nothing", "member", 404),
        ("GET", "/state", "member", 200),
        ("GET", "/search?q=kunde", "member", 200),
        ("GET", "/search", "member", 422),
        ("GET", f"/things/{firm}", "member", 200),
        ("GET", f"/things/{uuid.uuid4()}", "member", 404),
        ("GET", "/sources", "member", 403),
        ("GET", "/sources", "org_admin", 200),
    ]
    for method, path, role, status in asked:
        got = await _call(chart, method, path, role=role)
        assert (got.status_code, got.headers.get("Cache-Control")) == (status, "no-store"), path
    async with api() as client:
        got = await client.get(f"{WORLD}/own/entries")
        assert got.status_code in (401, 403) and got.headers["Cache-Control"] == "no-store"
        # The rest of the app is as it was.
        assert "Cache-Control" not in (await client.get("/health")).headers


async def test_a_search_that_is_too_broad_is_refused(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna = await chart.person("anna")
    await _entry(chart, await _source(chart, anna))
    monkeypatch.setattr(own_read, "entries", AsyncMock(side_effect=own_read.TooBroad))
    got = await _call(chart, "GET", "/own/entries", params={"q": "e"})
    assert (got.status_code, got.json()) == (422, {"detail": {"code": "too_broad"}})
    assert got.headers["cache-control"] == "no-store"
