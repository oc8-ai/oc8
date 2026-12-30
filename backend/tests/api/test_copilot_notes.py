"""`/copilot/notes` as the person's own page uses it."""

from __future__ import annotations

import asyncio
import datetime as dt
import gzip
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import AsyncClient, Response
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.data_rights.touched import AREAS_KEY, CONFIDENTIAL_KNOWLEDGE
from oc8.main import create_app
from oc8.memory.router import LOCAL_ONLY_KEY
from tests.api.test_copilot_member import _client, _headers
from tests.backup.test_oscar_chats_stay_out import _export
from tests.conftest import AppSessionFactory
from tests.copilot.test_better_notes import SECRET, _Words

pytestmark = pytest.mark.asyncio

LATER = "2999-01-01"


class Page:
    def __init__(self, client: AsyncClient, sessions: AppSessionFactory) -> None:
        self.client, self.sessions, self.tenant = client, sessions, uuid.uuid4()

    async def call(
        self, method: str, path: str = "", body: Any = None, who: str = "op"
    ) -> Response:
        return await self.client.request(
            method,
            f"/api/v1/copilot/notes{path}",
            json=body,
            headers=_headers(self.tenant, who),
        )

    async def save(self, content: str, who: str = "op", **fields: Any) -> Any:
        made = await self.call("POST", "", {"content": content, **fields}, who)
        assert made.status_code == 201, made.text
        return made.json()

    async def contents(self, who: str = "op") -> list[str]:
        listed = (await self.call("GET", who=who)).json()
        return sorted(n["content"] for n in listed if not n["archived"])


@pytest.fixture
async def page(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Page]:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _Words())
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        yield Page(client, app_session)


async def test_a_person_writes_a_note_of_their_own(page: Page) -> None:
    made = await page.save("Call me Lisa\nnot Elisabeth")
    assert (made["kind"], made["title"], made["expiresAt"]) == ("lookup", "Call me Lisa", None)
    assert made["writtenByMe"] is True
    always = await page.save("Berlin office", kind="always", title="Where", lastDay=LATER)
    assert (always["kind"], always["title"]) == ("always", "Where")
    assert dt.datetime.fromisoformat(always["expiresAt"]).year == 2999
    assert await page.contents("op2") == []


async def test_what_is_set_on_a_note_can_be_changed_and_taken_off(page: Page) -> None:
    note = await page.save("Berlin office", kind="always", title="Where", lastDay=LATER)

    async def change(**fields: Any) -> Any:
        done = await page.call("PATCH", f"/{note['id']}", fields)
        assert done.status_code == 200, done.text
        return done.json()

    assert (await change(content="Bonn office"))["title"] == "Where", "what is not named stays"
    assert (await change(kind="lookup"))["content"] == "Bonn office"
    assert (await change(lastDay=None))["expiresAt"] is None
    assert (await change(title=None))["title"] == "Bonn office"
    # The first line given as the title is no title of its own.
    assert (await change(title="Bonn office"))["title"] == "Bonn office"
    assert (await change(content="Kiel office"))["title"] == "Kiel office"


async def test_an_expired_note_is_listed_and_can_be_prolonged(page: Page) -> None:
    note = await page.save("On holiday", lastDay=LATER)
    past = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    async with page.sessions(page.tenant) as db:
        (await db.get_one(m.MemoryRecord, uuid.UUID(note["id"]))).expires_at = past
    (listed,) = (await page.call("GET")).json()
    assert dt.datetime.fromisoformat(listed["expiresAt"]) == past
    # Its wording may be mended without giving it a new end.
    assert (await page.call("PATCH", f"/{note['id']}", {"content": "Away"})).status_code == 200
    assert (
        await page.call("PATCH", f"/{note['id']}", {"lastDay": "2020-02-01"})
    ).status_code == 422
    done = await page.call("PATCH", f"/{note['id']}", {"lastDay": LATER})
    assert done.status_code == 200 and done.json()["expiresAt"].startswith("2999")


async def test_the_page_shows_a_similar_note_first(page: Page) -> None:
    old = await page.save("Send me updates in the morning")
    new = {"content": "Send me updates in the evening"}
    asked = await page.call("POST", "", new)
    assert asked.status_code == 409
    detail = asked.json()["detail"]
    assert detail["code"] == "similar_notes"
    assert [note["id"] for note in detail["notes"]] == [old["id"]]
    assert await page.contents() == ["Send me updates in the morning"]
    await page.save(**new, keepBoth=True)
    await page.save("Send me updates at noon", replaces=[old["id"]])
    assert await page.contents() == ["Send me updates at noon", "Send me updates in the evening"]


async def test_what_is_replaced_leaves_nothing_the_form_did_not_show(page: Page) -> None:
    old = await page.save("Call me Lisa", kind="always", title="Name", lastDay=LATER)
    new = await page.save("Call me Liz", replaces=[old["id"]])
    assert (new["kind"], new["title"], new["lastDay"]) == ("lookup", "Call me Liz", None)


async def test_the_last_day_is_that_of_the_organisation(page: Page) -> None:
    async with page.sessions(page.tenant) as db:
        zone = "Pacific/Auckland"
        db.add(m.Organization(id=page.tenant, slug=str(page.tenant), name="A", timezone=zone))
    note = await page.save("On holiday", lastDay="2999-07-01")
    end = dt.datetime.fromisoformat(note["expiresAt"])
    assert end == dt.datetime(2999, 7, 1, 12, tzinfo=dt.UTC)
    assert note["lastDay"] == "2999-07-01"
    changed = await page.call("PATCH", f"/{note['id']}", {"lastDay": "2999-07-02"})
    assert changed.json()["lastDay"] == "2999-07-02"


async def test_nobody_waits_for_a_note_oscar_is_changing(page: Page) -> None:
    """His run may hold it for minutes."""
    note = await page.save("Send me updates")
    old = await page.save("Berlin office")
    lesson = await page.save("List sums first")
    async with page.sessions(page.tenant) as db:
        (await db.get_one(m.MemoryRecord, uuid.UUID(old["id"]))).archived_at = dt.datetime.now(
            dt.UTC
        )
        proposal = await db.get_one(m.MemoryRecord, uuid.UUID(lesson["id"]))
        proposal.origin, proposal.status = "learned", "pending"
    async with page.sessions(page.tenant) as db:
        await db.execute(select(m.MemoryRecord).with_for_update())
        for method, path, body in (
            ("PATCH", f"/{note['id']}", {"content": "x"}),
            ("DELETE", f"/{note['id']}", None),
            ("POST", "", {"content": "x", "replaces": [note["id"]]}),
            ("POST", f"/{old['id']}/restore", None),
            ("POST", f"/{lesson['id']}/accept", None),
            ("POST", f"/{lesson['id']}/reject", None),
        ):
            refused = await asyncio.wait_for(page.call(method, path, body), 5)
            assert refused.status_code == 409, (method, path)
            assert refused.json()["detail"]["code"] == "note_busy"
    done = await page.call("PATCH", f"/{note['id']}", {"content": "x"})
    assert done.status_code == 200


async def test_each_refusal_has_a_code_for_the_page(page: Page) -> None:
    note = await page.save("The router")
    lesson = await page.save("List sums first")
    async with page.sessions(page.tenant) as db:
        (await db.get_one(m.MemoryRecord, uuid.UUID(lesson["id"]))).origin = "learned"
    for of, body, code in (
        (note, {"content": SECRET}, "credential"),
        (note, {"lastDay": "2020-01-01"}, "past_end"),
        (note, {"lastDay": "9999-12-31"}, "far_end"),
        (note, {"lastDay": "9000-01-01"}, "far_end"),
        (lesson, {"content": "word " * 200}, "lesson_too_long"),
    ):
        refused = await page.call("PATCH", f"/{of['id']}", body)
        assert refused.status_code == 422
        assert refused.json()["detail"]["code"] == code
    refused = await page.call("POST", f"/{note['id']}/restore")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "note_changed")


async def test_a_note_with_an_end_too_far_away_does_not_cost_the_list(page: Page) -> None:
    """One that is there already. It is not brought back, but its end can be changed."""
    async with page.sessions(page.tenant) as db:
        zone = "Europe/Berlin"
        db.add(m.Organization(id=page.tenant, slug=str(page.tenant), name="A", timezone=zone))
    note = await page.save("Likes tea")
    old = await page.save("Berlin office")
    async with page.sessions(page.tenant) as db:
        for one in (note, old):
            stored = await db.get_one(m.MemoryRecord, uuid.UUID(one["id"]))
            stored.expires_at = dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.UTC)
        stored.archived_at = dt.datetime.now(dt.UTC)
    listed = await page.call("GET")
    assert {n["lastDay"] for n in listed.json()} == {"9999-12-31"}
    refused = await page.call("POST", f"/{old['id']}/restore")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "far_end")
    for body in ({"content": "Likes green tea"}, {"lastDay": LATER}):
        changed = await page.call("PATCH", f"/{note['id']}", body)
        assert changed.status_code == 200, changed.text


async def test_no_way_past_the_cap(page: Page) -> None:
    async def refused(method: str, path: str, body: Any = None) -> None:
        answer = await page.call(method, path, body)
        assert answer.status_code == 409, answer.text
        assert answer.json()["detail"]["code"] == "always_full"
        assert answer.json()["detail"]["notes"]

    aside = await page.save("x" * 600, kind="always")
    async with page.sessions(page.tenant) as db:
        note = await db.get_one(m.MemoryRecord, uuid.UUID(aside["id"]))
        note.archived_at = dt.datetime.now(dt.UTC)
    ended = await page.save("y" * 600, kind="always", lastDay=LATER)
    async with page.sessions(page.tenant) as db:
        note = await db.get_one(m.MemoryRecord, uuid.UUID(ended["id"]))
        note.expires_at = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    first = await page.save("a" * 1000, kind="always")
    await page.save("b" * 1000, kind="always")
    other = await page.save("c")
    await refused("POST", "", {"content": "d", "kind": "always"})
    await refused("PATCH", f"/{other['id']}", {"kind": "always"})
    await refused("PATCH", f"/{first['id']}", {"content": "a" * 1001})
    await refused("PATCH", f"/{ended['id']}", {"lastDay": LATER})
    await refused("POST", f"/{aside['id']}/restore")
    held = {n["id"]: n for n in (await page.call("GET")).json()}
    assert held[other["id"]]["kind"] == "lookup"
    assert held[first["id"]]["content"] == "a" * 1000
    assert held[aside["id"]]["archived"] is True
    # As long as before is no more than before.
    same = await page.call("PATCH", f"/{first['id']}", {"content": "e" * 1000})
    assert same.status_code == 200


async def test_a_colleagues_note_can_be_neither_changed_nor_replaced(page: Page) -> None:
    theirs = await page.save("Looking for a new job", "op2")
    unknown = str(uuid.uuid4())
    for body in ({"content": "x"}, {"kind": "always"}, {"title": "x"}, {"lastDay": LATER}):
        answers = [await page.call("PATCH", f"/{of}", body) for of in (theirs["id"], unknown)]
        assert [a.status_code for a in answers] == [404, 404]
        assert answers[0].json() == answers[1].json()
    answers = [
        await page.call("POST", "", {"content": "x", "replaces": [of]})
        for of in (theirs["id"], unknown)
    ]
    assert [a.status_code for a in answers] == [404, 404]
    assert answers[0].json() == answers[1].json()
    assert await page.contents("op2") == ["Looking for a new job"]
    assert await page.contents() == []
    # Nor is it told that there is one like it.
    await page.save("Looking for a new job")


async def test_a_password_is_refused_on_the_page(page: Page) -> None:
    value = SECRET.removeprefix("password: ")
    note = await page.save("The router")
    for body in ({"content": SECRET}, {"title": SECRET}, {"title": "Password", "content": value}):
        for method, path in (("POST", ""), ("PATCH", f"/{note['id']}")):
            refused = await page.call(method, path, {"content": "The router", **body})
            assert refused.status_code == 422, (method, body)
            assert value not in refused.text
    title = await page.call("PATCH", f"/{note['id']}", {"content": value})
    assert title.status_code == 200
    # The title alone makes a password of what is there.
    refused = await page.call("PATCH", f"/{note['id']}", {"title": "Password"})
    assert refused.status_code == 422


async def test_wrong_values_are_refused(page: Page) -> None:
    for wrong in (
        {"content": " "},
        {"content": "x", "kind": "sometimes"},
        {"content": "x", "title": "x" * 81},
        {"content": "x", "lastDay": "2020-01-01"},
        {"content": "x", "lastDay": "friday"},
        {"content": "x", "lastDay": "9999-12-31"},
        {"content": "x" * 4001},
    ):
        assert (await page.call("POST", "", wrong)).status_code == 422, wrong
    assert await page.contents() == []


async def test_an_administrator_reads_no_note(page: Page) -> None:
    """`op` is one: not in a list, nor singly, in the export or in the audit trail."""
    words = "Looking for a new job"
    note = await page.save(words, "op2", title="Job hunt", kind="always")
    assert (await page.call("PATCH", f"/{note['id']}", {"title": "Jobs"}, "op2")).is_success
    async with page.sessions(page.tenant) as db:
        oscar = (await get_or_create_assistant(db, tenant_id=page.tenant)).id
        db.add(m.Organization(id=page.tenant, slug=str(page.tenant), name="Acme"))
    memory = f"/api/v1/agents/{oscar}/memory"
    headers = _headers(page.tenant)
    listed = await page.client.get(memory, headers=headers)
    assert listed.status_code == 200 and listed.json()["records"] == []
    for method, body in (("PATCH", {"content": "x"}), ("DELETE", None)):
        single = await page.client.request(
            method, f"{memory}/{note['id']}", json=body, headers=headers
        )
        assert single.status_code == 404, method
    assert (await page.call("GET")).json() == []
    exported = gzip.decompress(await _export(page.sessions, page.tenant))
    assert words.encode() not in exported and b"Jobs" not in exported
    assert (await page.call("DELETE", f"/{note['id']}")).status_code == 404
    assert (await page.call("DELETE", f"/{note['id']}", who="op2")).status_code == 204
    async with page.sessions(page.tenant) as db:
        trail = " ".join(str(e.resource) for e in await db.scalars(select(m.AuditEvent)))
    assert words not in trail and "Job" not in trail


async def test_the_page_says_which_notes_are_for_a_local_model_only(page: Page) -> None:
    """Not while Oscar is set to one: it is given them all."""

    async def set_to(locality: str) -> dict[str, bool]:
        async with page.sessions(page.tenant) as db:
            oscar = await get_or_create_assistant(db, tenant_id=page.tenant)
            assert oscar.model_config_id is not None
            (await db.get_one(m.ModelConfig, oscar.model_config_id)).locality = locality
        listed = (await page.call("GET")).json()
        return {note["title"]: note["localModelOnly"] for note in listed}

    async with page.sessions(page.tenant) as db:
        db.add(m.ModelConfig(tenant_id=page.tenant, provider="zz_unknown", model="x"))
    await set_to("cloud")
    held = [await page.save(f"{name} budget", kind="always") for name in ("Heron", "Kite")]
    assert [note["localModelOnly"] for note in held] == [False, False]
    async with page.sessions(page.tenant) as db:
        note = await db.get_one(m.MemoryRecord, uuid.UUID(held[0]["id"]))
        note.record_metadata = {**note.record_metadata, LOCAL_ONLY_KEY: True}
    assert await set_to("cloud") == {"Heron budget": True, "Kite budget": False}
    assert await set_to("local") == {"Heron budget": False, "Kite budget": False}


async def test_the_page_says_which_notes_oscar_reads_only_when_needed(page: Page) -> None:
    """Only that, not what they come from, and only of those he still uses."""
    held = {}
    for name in ("Heron", "Osprey", "Kite", "Crane"):
        held[name] = await page.save(f"{name} budget", kind="always")
        assert held[name]["onlyWhenNeeded"] is False
    async with page.sessions(page.tenant) as db:
        for name, entry in (
            ("Heron", CONFIDENTIAL_KNOWLEDGE),
            ("Osprey", "odoo:sales"),
            ("Kite", CONFIDENTIAL_KNOWLEDGE),
        ):
            note = await db.get_one(m.MemoryRecord, uuid.UUID(held[name]["id"]))
            note.record_metadata = {**note.record_metadata, AREAS_KEY: [entry]}
            if name == "Kite":
                note.expires_at = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
    listed = await page.call("GET")
    assert {n["title"] for n in listed.json() if n["onlyWhenNeeded"]} == {
        "Heron budget",
        "Osprey budget",
    }
    assert "odoo" not in listed.text and "confidential" not in listed.text
    changed = await page.call("PATCH", f"/{held['Heron']['id']}", {"title": "Bird"})
    assert changed.json()["onlyWhenNeeded"] is True
