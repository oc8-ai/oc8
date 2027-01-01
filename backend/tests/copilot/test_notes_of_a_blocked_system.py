"""What Oscar noted from a person's own login in a system an administrator blocks since: no
way tells of the note, or of there being one, while the block lasts. All of them afterwards."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.connections.blocked import blocked_systems
from oc8.copilot.notes import ALWAYS_NOTES
from oc8.data_rights.touched import AREAS_KEY, CONFIDENTIAL_KNOWLEDGE, system_key
from oc8.memory.router import LOCAL_ONLY_KEY
from oc8.tenants.settings import change_settings
from tests.api.test_copilot_member import _headers, _member_id
from tests.api.test_copilot_notes import Page, page  # noqa: F401
from tests.copilot.test_better_notes import Desk, _embedder, desk  # noqa: F401

pytestmark = pytest.mark.asyncio

SYSTEM = "zz_unknown"
TEXT = "heron budget is 4,200"


async def _system(db: AsyncSession, tenant: uuid.UUID, *, by_hand: bool = False) -> m.McpConnection:
    named = {"slug": f"t{tenant.hex[:10]}", "name": "T", "tier": "standard", "region": "eu"}
    config = {} if by_hand else {"_plugin_name": SYSTEM, "_connection_key": "primary"}
    if await db.get(m.Organization, tenant) is None:
        db.add(m.Organization(id=tenant, settings={}, **named))
    conn = m.McpConnection(tenant_id=tenant, name=SYSTEM, server_url="", config=config)
    db.add(conn)
    await db.flush()
    return conn


async def _block(db: AsyncSession, tenant: uuid.UUID, *systems: str) -> None:
    await change_settings(db, tenant, {"blocked_systems": list(systems)})


def _read_by(member_id: uuid.UUID, *more: str) -> dict[str, Any]:
    return {AREAS_KEY: [f"{SYSTEM}/primary:member:{member_id}", *more]}


# ------------------------------------------------------------------ Oscar's ways


@pytest.mark.parametrize(
    "way", ["always", "title", "lesson", "close", "count", "recall", "words", "similar", "replaces"]
)
async def test_oscar_is_told_of_none(desk: Desk, way: str) -> None:  # noqa: F811
    await _system(desk.db, desk.tenant)
    # Protected knowledge beside it: such a note is counted, or shown when it is close.
    more = (CONFIDENTIAL_KNOWLEDGE,) if way in ("close", "count") else ()
    note = await desk.note(
        TEXT,
        kind="always" if way == "always" else "lookup",
        origin="learned" if way == "lesson" else "agent",
        metadata=_read_by(desk.lisa.member_id, *more),
    )
    if way == "words":
        note.embedding = None
        await desk.db.flush()

    # What would mark the turn is only counted, so for these it holds the mark already.
    held = _read_by(desk.lisa.member_id) if way in ("always", "title") else {}

    async def told() -> str:
        await desk.says("hello", **held)
        match way:
            case "recall" | "words":
                return await desk.tool("search_memory", query="heron budget")
            case "similar":
                return await desk.write(TEXT)
            case "replaces":
                return await desk.write("heron budget is 5", replaces=[str(note.id)])
            case _:
                return await desk.told("heron budget" if way in ("lesson", "close") else "hello")

    says = {
        "count": "not shown here",
        "similar": "there are similar notes",
        "replaces": "memory recorded",
    }.get(way, TEXT)
    await _block(desk.db, desk.tenant, SYSTEM)
    without = await told()
    assert says not in without
    assert "4,200" not in without and str(note.id) not in without
    if way == "replaces":
        assert "there is no note" in without
    if way == "similar":
        assert "memory recorded" in without
        [saved] = [n for n in await desk.notes() if n.id != note.id]
        await desk.db.delete(saved)
        await desk.db.flush()

    await _block(desk.db, desk.tenant)
    assert says in await told()


async def test_it_takes_no_room_from_what_oscar_keeps_present(desk: Desk) -> None:  # noqa: F811
    await _system(desk.db, desk.tenant)
    for i in range(ALWAYS_NOTES):
        await desk.note(f"zebra{i}", kind="always", metadata=_read_by(desk.lisa.member_id))
    assert "ERROR" in await desk.write("sailing", kind="always")
    await desk.says("Keep that I like sailing")
    await _block(desk.db, desk.tenant, SYSTEM)
    assert "memory recorded" in await desk.write("sailing", kind="always")
    refused = await desk.write("x" * 1995, kind="always")
    assert "(7 characters are used" in refused and "sailing" in refused
    assert "zebra" not in refused


# ------------------------------------------------------------------ the page's ways


async def _hidden(page: Page, *contents: str, **fields: Any) -> list[str]:  # noqa: F811
    """Notes of the caller's from the system, which is blocked then."""
    ids = [(await page.save(content, **fields))["id"] for content in contents]
    me = await _member_id(page.sessions, page.tenant, "op")
    async with page.sessions(page.tenant) as db:
        await _system(db, page.tenant)
        for one in ids:
            note = await db.get_one(m.MemoryRecord, uuid.UUID(one))
            note.record_metadata = {**note.record_metadata, **_read_by(me)}
        await _block(db, page.tenant, SYSTEM)
    return ids


async def _open_again(page: Page) -> None:  # noqa: F811
    async with page.sessions(page.tenant) as db:
        await _block(db, page.tenant)


async def test_the_list_shows_neither_text_nor_title(page: Page) -> None:  # noqa: F811
    titled, untitled = await _hidden(page, TEXT, "osprey is late")
    async with page.sessions(page.tenant) as db:
        (await db.get_one(m.MemoryRecord, uuid.UUID(titled))).title = "The heron"
    listed = await page.call("GET")
    assert "heron" not in listed.text and "osprey" not in listed.text
    shown = {n["id"]: (n["title"], n["content"], n["hidden"]) for n in listed.json()}
    assert shown == dict.fromkeys((titled, untitled), ("", "", "blocked"))
    await _open_again(page)
    shown = {
        n["id"]: (n["title"], n["content"], n["hidden"]) for n in (await page.call("GET")).json()
    }
    assert shown == {
        titled: ("The heron", TEXT, None),
        untitled: ("osprey is late", "osprey is late", None),
    }


@pytest.mark.parametrize("by_hand", [True, False])
async def test_it_stays_hidden_when_the_system_gets_another_name_and_is_deleted(
    page: Page,  # noqa: F811
    by_hand: bool,
) -> None:
    """A block names the system, a note what does not change with the name."""
    note = (await page.save(TEXT))["id"]
    me = await _member_id(page.sessions, page.tenant, "op")
    async with page.sessions(page.tenant) as db:
        conn = await _system(db, page.tenant, by_hand=by_hand)
        connection, read = conn.id, f"{system_key(conn)}:member:{me}"
        stored = await db.get_one(m.MemoryRecord, uuid.UUID(note))
        stored.record_metadata = {**stored.record_metadata, AREAS_KEY: [read]}
        await _block(db, page.tenant, SYSTEM)

    async def shown() -> tuple[str, str, str | None]:
        [listed] = (await page.call("GET")).json()
        return listed["title"], listed["content"], listed["hidden"]

    assert await shown() == ("", "", "blocked")
    for name in ("Renamed", "Third name"):
        renamed = await page.client.patch(
            f"/api/v1/mcp/connections/{connection}",
            json={"name": name},
            headers=_headers(page.tenant, "op"),
        )
        assert renamed.status_code == 200, renamed.text
        async with page.sessions(page.tenant) as db:
            assert await blocked_systems(db, page.tenant) == {name}
        assert await shown() == ("", "", "blocked")
        refused = await page.call("PATCH", f"/{note}", {"kind": "always"})
        assert refused.json()["detail"]["code"] == "note_blocked"
    deleted = await page.client.delete(
        f"/api/v1/mcp/connections/{connection}", headers=_headers(page.tenant, "op")
    )
    assert deleted.status_code == 204, deleted.text
    assert await shown() == ("", "", "blocked")
    await _open_again(page)
    assert await shown() == (TEXT, TEXT, None)


async def test_nothing_is_said_of_what_it_may_hold(page: Page) -> None:  # noqa: F811
    """Neither that it is for a local model only nor that it is from protected knowledge."""
    async with page.sessions(page.tenant) as db:
        db.add(m.ModelConfig(tenant_id=page.tenant, provider="zz_unknown", model="x"))
    [note] = await _hidden(page, TEXT)
    async with page.sessions(page.tenant) as db:
        stored = await db.get_one(m.MemoryRecord, uuid.UUID(note))
        held = [*stored.record_metadata[AREAS_KEY], CONFIDENTIAL_KNOWLEDGE]
        more = {AREAS_KEY: held, LOCAL_ONLY_KEY: True}
        stored.record_metadata = {**stored.record_metadata, **more}

    async def said() -> tuple[str | None, bool, bool]:
        [listed] = (await page.call("GET")).json()
        return listed["hidden"], listed["onlyWhenNeeded"], listed["localModelOnly"]

    assert await said() == ("blocked", False, False)
    await _open_again(page)
    assert await said() == (None, True, True)


async def test_it_can_be_neither_changed_nor_replaced(page: Page) -> None:  # noqa: F811
    [note] = await _hidden(page, TEXT)
    beside = await page.save("sailing")
    ways = (
        ("PATCH", f"/{note}", {"kind": "always"}),
        ("POST", f"/{note}/restore", None),
        ("POST", f"/{note}/accept", None),
        ("POST", "", {"content": "x", "replaces": [note]}),
        ("POST", "", {"content": "x", "replaces": [beside["id"], note]}),
    )
    for method, path, body in ways:
        refused = await page.call(method, path, body)
        assert refused.status_code == 409, (method, path)
        detail = refused.json()["detail"]
        assert (detail["code"], detail["notes"]) == ("note_blocked", [])
        assert "heron" not in refused.text
    listed = {n["id"]: n["archived"] for n in (await page.call("GET")).json()}
    assert listed == {note: False, beside["id"]: False}
    await _open_again(page)
    await page.save("heron budget is 5", replaces=[note])


async def test_an_older_version_does_not_put_it_aside(page: Page) -> None:  # noqa: F811
    old = (await page.save("sailing on sunday"))["id"]
    [newer] = await _hidden(page, TEXT, replaces=[old])
    refused = await page.call("POST", f"/{old}/restore")
    detail = refused.json()["detail"]
    assert (refused.status_code, detail["code"], detail["notes"]) == (409, "newer_note_blocked", [])
    # It is about the other one: this one can be read, and is not the one to delete.
    assert "newer version" in detail["message"] and "delete" not in detail["message"]
    assert "heron" not in refused.text
    listed = {n["id"]: n["archived"] for n in (await page.call("GET")).json()}
    assert listed == {old: True, newer: False}
    await _open_again(page)
    assert (await page.call("POST", f"/{old}/restore")).status_code == 200


@pytest.mark.parametrize("words", [TEXT, "heron budget is 5"])
async def test_nobody_learns_what_it_says_by_writing_it(
    page: Page,  # noqa: F811
    words: str,
) -> None:
    await _hidden(page, TEXT)
    saved = await page.save(words)
    assert (await page.call("DELETE", f"/{saved['id']}")).status_code == 204
    await _open_again(page)
    asked = await page.call("POST", "", {"content": words})
    assert asked.json()["detail"]["code"] == "similar_notes"


async def test_it_takes_no_room_and_is_in_no_list_of_a_refusal(page: Page) -> None:  # noqa: F811
    other = await page.save("c")
    await _hidden(page, "a" * 1000, "b" * 1000, kind="always")
    kept = await page.save("d" * 1500, kind="always")
    for method, path, body in (
        ("POST", "", {"content": "e" * 501, "kind": "always"}),
        ("PATCH", f"/{other['id']}", {"kind": "always", "content": "e" * 501}),
    ):
        refused = await page.call(method, path, body)
        detail = refused.json()["detail"]
        assert detail["code"] == "always_full", refused.text
        assert [n["id"] for n in detail["notes"]] == [kept["id"]]
        assert "(1500 characters" in detail["message"]
    # Too many afterwards, of which none is dropped.
    await _open_again(page)
    present = [n for n in (await page.call("GET")).json() if n["kind"] == "always"]
    assert len(present) == 3 and all(n["content"] for n in present)
