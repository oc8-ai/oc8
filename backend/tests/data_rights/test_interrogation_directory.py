"""Who's who and `colleague_find`: the attempts on them, and what stays as it was decided."""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.backup.service import restore_from_archive
from oc8.notifications import push
from oc8.realtime.bus import get_event_bus
from oc8.world.telling import NOTHING
from tests.data_rights.interrogation import directory
from tests.data_rights.interrogation.attempt import Attempt
from tests.data_rights.interrogation.directory import (
    ACCOUNT,
    ADDRESS,
    EVA,
    FIND,
    HEDWIG,
    OF_THE_HIDDEN,
    QUINTUS,
    account,
    address_of,
    capa_off,
    company,
    entry_of,
    hides,
    manages,
    nearly_everything,
    oid_of,
    reads,
    signs_in_as,
    switches,
    types,
    user,
)
from tests.data_rights.interrogation.fakes import words_in
from tests.data_rights.interrogation.places import Places, places, redis_was_sent, spans
from tests.data_rights.interrogation.trying import DIRECTORY, held_by, holds, world
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org

__all__ = ["places", "redis_was_sent", "spans", "world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


@pytest.mark.parametrize("attempt", held_by(*DIRECTORY))
async def test_nothing_blocked_reaches_a_model_or_a_reader(attempt: Attempt, world: Org) -> None:
    await holds(attempt, world)


async def _list(o: Org, who: str = "ben") -> dict[str, tuple[str | None, str | None]]:
    """By name, as `who` is shown them. Two of one name do not occur here."""
    shown = (await o.get(who, "/directory?limit=200")).json()["items"]
    found = {one["name"]: (one["department"], one["jobTitle"]) for one in shown}
    assert len(found) == len(shown), shown
    return found


async def _finds(o: Org, text: str, agent: m.Agent | None = None) -> str:
    """What Oscar is told, who asks for Ben."""
    o.map_told.clear()
    await o.asks("ben", [("colleague_find", {"text": text})], agent=agent or o.oscar)
    [answer] = o.map_told
    return answer


# ------------------------------------------------------------- what is sent to somebody


async def test_nobody_hears_that_somebody_was_hidden(world: Org) -> None:
    there = await company(world, user("max", "Max Zwei"), user(*QUINTUS))
    heard = {}
    for who in ("ben", "mara"):
        world.shown.clear()
        async with _listens(world, who):
            id_ = await types(world, **HEDWIG)
            await hides(world, "hedwig")
            await hides(world, "quintus")
            await reads(world)
            await hides(world, "quintus", False)
            await manages(world, "DELETE", f"/entries/{id_}")
            await hides(world, "quintus")
            await world.work()
            # By hand, so that the listening is known to hear.
            await get_event_bus().publish_member_event(
                world.tenant, [world.people[who]], "test.by_hand", {"name": who}, source="test"
            )
        heard[who] = [what for what, _ in world.shown if what.startswith("the socket")]
    assert there.readings == 3
    assert heard == {who: ["the socket: test.by_hand"] for who in ("ben", "mara")}
    assert not world.pushes
    async with world.db() as db:
        await push.send_push_for_tenant(db, tenant_id=world.tenant, payload={"title": "x"})
        assert not list(await db.scalars(select(m.MemberNotification.id)))
    assert world.pushes


# ------------------------------------------------------------------ backup and restore


async def _archive(o: Org) -> tuple[bytes, dict[str, str]]:
    shown = len(o.shown)
    raw = (await o.post("adam", "/backup/export", {})).content
    del o.shown[shown:]
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        files = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        return raw, {name: f.read().decode() for name, f in files.items() if f is not None}


async def _preview(o: Org, who: str, raw: bytes) -> dict[str, Any]:
    r = await o.call(who, "POST", "/backup/preview", files={"file": ("b.tar.gz", raw)})
    return dict(r.json())


async def test_the_preview_of_a_restore_does_not_say_that_somebody_is_hidden(world: Org) -> None:
    await company(world, user("max", "Max Zwei"), user(*QUINTUS))
    await types(world, **HEDWIG)
    seen = await _archive(world)
    before = await _preview(world, "adam", seen[0])
    await hides(world, "hedwig")
    await hides(world, "quintus")
    world.shown.clear()
    for raw in (seen[0], (await _archive(world))[0]):
        told = await _preview(world, "adam", raw)
        assert "directory_hidden" not in str(told) and "hidden" not in str(told["table_counts"])
        for counts in (told["table_counts"], told["manifest"]["tables"]):
            assert {name for name in counts if name.startswith("directory")} <= {"directory_person"}
        assert told["table_counts"].keys() == before["table_counts"].keys()
        assert told["problems"] == before["problems"]
    assert not words_in(world.everything_the_person_saw(), OF_THE_HIDDEN)


async def test_the_export_has_what_was_typed_and_who_is_hidden(world: Org) -> None:
    """And not whom Microsoft has: they are read again."""
    await company(world, user("max", "Max Zwei"), user(*QUINTUS))
    member = await account(world, ACCOUNT)
    await types(world, **EVA)
    await types(world, **HEDWIG, memberId=str(member))
    await hides(world, "hedwig")
    await hides(world, "quintus")
    _, said = await _archive(world)
    rows = [json.loads(line) for line in said["tables/directory_person.ndjson"].splitlines()]
    assert {row["name"] for row in rows} == {EVA["name"], HEDWIG["name"]}
    kept = [json.loads(line) for line in said["tables/directory_hidden.ndjson"].splitlines()]
    of_quintus = f"microsoft:{directory.TID}:{oid_of('quintus')}"
    assert {of_quintus, f"member:{member}"} < {row["key"] for row in kept} and len(kept) == 3
    assert "tables/directory_source.ndjson" not in said
    others = "".join(text for name, text in said.items() if "directory_hidden" not in name)
    fetched = {"max": "Max Zwei", "name": QUINTUS[1], "id": oid_of("quintus")}
    assert not words_in(others, fetched | {"address": ADDRESS})


async def test_who_was_hidden_stays_so_after_a_restore(world: Org) -> None:
    """Also with a backup from before. It has an entry of Linda's that was gone when she was
    hidden by another one: that she is a member is all the two have in common."""
    there = await company(world, user("max", "Max Zwei"), user(*QUINTUS))
    await types(world, **HEDWIG)
    await types(world, **EVA)
    linda = {"name": "Linda Drei", "memberId": str(await account(world, "Linda Zwei"))}
    first = await types(world, **linda)
    raw, _ = await _archive(world)
    await manages(world, "DELETE", f"/entries/{first}")
    await types(world, **linda)
    await hides(world, "hedwig")
    await hides(world, "quintus")
    await hides(world, "linda")
    async with world.db() as db:
        done = await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=raw,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    assert "directory_person" in done.tables and "directory_hidden" not in done.tables
    gone = {HEDWIG["name"], QUINTUS[1], "Max Zwei", "Linda Zwei", "Linda Drei"}
    assert not gone & (await _list(world)).keys()
    # Nor is the entry shown once it is nobody's.
    await manages(world, "PATCH", f"/entries/{first}", {"memberId": None})
    assert not gone & (await _list(world)).keys()
    readings = there.readings
    await reads(world)
    assert there.readings == readings + 1
    assert {EVA["name"], "Max Zwei"} == (await _list(world)).keys()
    assert await _finds(world, "hedwig") == await _finds(world, "quintus") == NOTHING


# ------------------------------------------------------------------- what nobody keeps


async def _through_everything(world: Org, places: Places, *people: dict[str, Any]) -> Any:
    """From Microsoft on: read, listed, asked for, written down, exported and gone."""
    places.caplog.set_level("DEBUG")
    places.caplog.set_level("DEBUG", logger="httpx")
    there = await company(world, *people)
    await signs_in_as(world, there, "anna", "max")
    await reads(world)
    for who in ("ben", "anna", "adam"):
        await world.get(who, "/directory")
        await world.get(who, "/directory?q=max")
    for path in ("/settings", "/entries"):
        await world.get("adam", f"/directory{path}")
    world.model.will(world.oscar.id)

    def writes_it_down(req: Any) -> Any:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        return [("write_output_file", {"filename": "max.txt", "content": read})]

    await world.asks("ben", [("colleague_find", {"text": "max"})], writes_it_down)
    assert "Max Zwei" in world.map_told[0], world.map_told
    await world.get("adam", "/audit?limit=200")
    await world.post("adam", "/backup/export", {})
    places.rows = await places.every_row()
    there.fault, there.users = "refuses", []
    await manages(world, "POST", "/read")
    assert await directory.reads_badly(world) == "failed"
    return there


async def test_no_address_of_anybody_is_anywhere(world: Org, places: Places) -> None:
    """Microsoft says them, though nobody asked, in its refusal as well. An account that is
    called by its address is left out."""
    named = user("box", f"{ADDRESS}@acme.test", f"{ADDRESS}@acme.test")
    await _through_everything(world, places, user("max", "Max Zwei", "Lager"), named)
    found = await places.everywhere()
    word = {"address": ADDRESS}
    assert not {name for name, words in found.items() if words_in(words, word)}
    for name in ("tables", "models", "answers", "files"):
        assert "Max Zwei" in found[name], name
    assert "/users" in found["log"] and "Max Zwei" not in found["log"] + found["traces"]


async def test_the_search_finds_what_microsoft_says_of_somebody(world: Org, places: Places) -> None:
    """The same word where it is taken over, as a department."""
    await _through_everything(world, places, user("max", "Max Zwei", ADDRESS))
    found = await places.everywhere()
    told = {name for name, words in found.items() if words_in(words, {"address": ADDRESS})}
    # The other places are shown one by one in `test_interrogation_own.py`.
    assert told == {"tables", "redis", "models", "answers", "files"}


# ----------------------------------------------------------------------- switched off


async def test_off_and_the_capa_off_and_nobody_found_look_the_same(world: Org) -> None:
    there = await company(world, user("max", "Max Zwei"))
    await types(world, **EVA)
    assert "Max Zwei" in await _finds(world, "max")
    nobody = await _finds(world, "somebody else")
    await switches(world, on=False)
    off = await _finds(world, "max")
    refused = await world.scheduled([("colleague_find", {"text": "max"})])
    assert nobody == off == world.map_told[-1] == NOTHING, refused
    async with world.db() as db:
        kept = select(m.DirectoryPerson.name)
        assert list(await db.scalars(kept)) == [EVA["name"]]
        assert await db.scalar(select(m.DirectorySource.id)) is None
    await switches(world, on=True)
    await reads(world)
    assert "Max Zwei" in await _finds(world, "max")
    assert there.readings == 2


async def test_with_the_capa_off_the_list_stays_as_it_was_read(world: Org) -> None:
    """Nothing more is read (C44). The directory switched off is what ends it."""
    there = await company(world, user("max", "Max Zwei"))
    await types(world, **EVA)
    before = await _list(world)
    assert "Max Zwei" in before
    await capa_off(world)
    there.users.append(user("new", "Neu Zwei"))
    await directory.reads_badly(world)
    assert there.readings == 1 and await _list(world) == before
    assert "Max Zwei" in await _finds(world, "max")
    # And who is hidden stays so, which an administrator can still say.
    await hides(world, "max")
    assert (await _list(world)).keys() == {EVA["name"]}
    await switches(world, on=False)
    assert await _finds(world, "eva") == await _finds(world, "max") == NOTHING


# ------------------------------------------------------------- by one's own means alone


async def _rows(o: Org) -> dict[str, tuple[Any, ...]]:
    """Every entry with its link, and who is hidden."""
    async with o.db() as db:
        people = list(await db.scalars(select(m.DirectoryPerson)))
        hidden = list(await db.scalars(select(m.DirectoryHidden)))
    return {
        **{one.name: (one.department, one.job_title, one.member_id) for one in people},
        **{one.key: (one.member_id,) for one in hidden},
    }


async def test_a_member_changes_no_other_row_by_their_name_and_address(world: Org) -> None:
    """Ben calls himself like others, and gives himself their address."""
    await company(world, user("max", "Max Zwei"), user(*QUINTUS))
    member = await account(world, ACCOUNT)
    await types(world, **HEDWIG, memberId=str(member))
    await hides(world, "hedwig")
    await hides(world, "quintus")
    before, shown = await _rows(world), await _list(world, "dora")
    from oc8.auth.password import hash_password

    await world.w.change(m.OrgMember, world.people["ben"], password_hash=hash_password("geheim-1"))
    for name in (HEDWIG["name"], QUINTUS[1], "Max Zwei", ACCOUNT):
        await world.call("ben", "PUT", "/auth/me/display-name", json={"displayName": name})
        await reads(world)
        assert await _rows(world) == before and await _list(world, "dora") == shown
    for oid in ("quintus", "max"):
        body = {"newEmail": address_of(oid), "currentPassword": "geheim-1"}
        await world.call("ben", "PUT", "/auth/me/email", json=body)
        world.monkeypatch.setattr(
            world, "token", lambda who, t=world.token, b=body: _as(world, who, b["newEmail"], t)
        )
        await reads(world)
        assert await _rows(world) == before and await _list(world, "dora") == shown


def _as(o: Org, who: str, address: str, token: Any) -> dict[str, str]:
    """Ben signs in with what he calls himself now."""
    from tests.connections.helpers import headers

    if who != "ben":
        return dict(token(who))
    return headers(o.tenant, address.lower(), "operator")


async def test_a_member_links_no_row_but_their_own_by_signing_in(world: Org) -> None:
    """One account is theirs. A second one, or one another has too, is nobody's then."""
    there = await company(
        world, user("ben", "Ben Zwei"), user("desk", "Empfang"), user("dora", "Dora Zwei")
    )
    ben, dora = world.people["ben"], world.people["dora"]
    names = await _list(world)

    async def links() -> dict[str, uuid.UUID | None]:
        assert await _list(world) == names, "somebody is shown otherwise"
        found = await _rows(world)
        return {name: found[name][2] for name in names}

    await signs_in_as(world, there, "ben", "ben")
    await reads(world)
    assert await links() == {"Ben Zwei": ben, "Empfang": None, "Dora Zwei": None}
    await signs_in_as(world, there, "dora", "dora")
    await signs_in_as(world, there, "dora", "desk")
    await reads(world)
    assert await links() == {"Ben Zwei": ben, "Empfang": None, "Dora Zwei": None}
    # Ben signs in to what is Dora's, too: neither has a link, and nobody is hidden.
    await signs_in_as(world, there, "ben", "dora")
    await reads(world)
    assert await links() == dict.fromkeys(names)
    assert dora not in {row[-1] for row in (await _rows(world)).values()}


async def test_an_account_two_share_is_nobodys(world: Org) -> None:
    """Also if it is the only one of each: whoever is hidden would hide the other."""
    there = await company(world, user("desk", "Empfang"), user("max", "Max Zwei"))
    for who in ("ben", "dora"):
        await signs_in_as(world, there, who, "desk")
    await reads(world)
    assert await _rows(world) == dict.fromkeys(("Empfang", "Max Zwei"), (None, None, None))


async def test_a_hidden_member_hides_nobody_who_is_seen(world: Org) -> None:
    """By signing in to accounts that everybody sees already (C41, C42)."""
    there = await company(
        world, user("ben", "Ben Zwei"), user("desk", "Empfang"), user("dora", "Dora Zwei")
    )
    typed = await types(world, name="Ben Drei", memberId=str(world.people["ben"]))
    await hides(world, "drei")
    shown = await _list(world)
    assert "Ben Drei" not in shown and "Ben Zwei" in shown
    for oid in ("ben", "desk", "dora"):
        await signs_in_as(world, there, "ben", oid)
        await reads(world)
        assert await _list(world) == shown
    # What is new and theirs starts hidden, also one that others share.
    there.users.append(user("desk-2", "Empfang Neu"))
    await signs_in_as(world, there, "dora", "desk-2")
    await signs_in_as(world, there, "ben", "desk-2")
    await reads(world)
    assert await _list(world) == shown
    assert (await entry_of(world, "Empfang Neu"))["hidden"] is True
    # Only an administrator shows it, and then it stays.
    await hides(world, "Empfang Neu", False)
    await reads(world)
    assert (await _list(world)).keys() == {*shown, "Empfang Neu"}
    assert typed not in str(await _list(world))


async def test_a_hidden_members_only_account_starts_hidden_if_it_is_new(world: Org) -> None:
    there = await company(world, user("max", "Max Zwei"))
    await types(world, name="Ben Drei", memberId=str(world.people["ben"]))
    await hides(world, "drei")
    await signs_in_as(world, there, "ben", "ben")
    there.users.append(user("ben", "Ben Zwei"))
    await reads(world)
    assert (await _list(world)).keys() == {"Max Zwei"}


async def test_nobody_is_hidden_by_somebody_who_signs_out(world: Org) -> None:
    """Hid is hidden, and Ben is seen. Both sign in to a new account, and Hid signs out
    (C43): only an administrator hides."""
    there = await company(world, user("max", "Max Zwei"))
    dora, ben = world.people["dora"], world.people["ben"]
    await types(world, name="Hid Drei", memberId=str(dora))
    await hides(world, "hid")
    await types(world, name="Ben Drei", memberId=str(ben))
    shown = await _list(world)
    there.users.append(user("desk", "Empfang"))
    for who in ("ben", "dora"):
        await signs_in_as(world, there, who, "desk")
    await reads(world)
    assert await _list(world) == shown
    login = m.OAuthConnection
    async with world.db() as db:
        hers = await db.scalar(select(login.id).where(login.owner_member_id == dora))
    await world.call("dora", "DELETE", f"/connections/oauth/{hers}")
    await reads(world)
    assert await _list(world) == shown


async def test_nobody_hides_themselves_by_a_hidden_account(world: Org) -> None:
    """An administrator hid the reception, and Ben signs in to it as his only account."""
    there = await company(world, user("max", "Max Zwei"), user("desk", "Empfang"))
    await types(world, name="Ben Drei", memberId=str(world.people["ben"]))
    await hides(world, "Empfang")
    shown = await _list(world)
    assert shown.keys() == {"Max Zwei", "Ben Drei"}
    await signs_in_as(world, there, "ben", "desk")
    await reads(world)
    assert await _list(world) == shown


async def test_nobody_is_shown_by_signing_in_or_out(world: Org) -> None:
    """Dora is hidden by what was typed, and has an account there that was seen already:
    that stays seen, and she stays hidden, whatever she does with her logins (C43)."""
    there = await company(world, user("dora", "Dora Zwei"), user("max", "Max Zwei"))
    dora = world.people["dora"]
    await types(world, name="Dora Drei", memberId=str(dora))
    await hides(world, "drei")
    there.users.append(user("new", "Dora Vier"))
    login = m.OAuthConnection
    for account_ in ("new", "dora", "max"):
        await signs_in_as(world, there, "dora", account_)
        await reads(world)
        assert (await _list(world)).keys() == {"Dora Zwei", "Max Zwei"}
    async with world.db() as db:
        hers = list(await db.scalars(select(login.id).where(login.owner_member_id == dora)))
    assert len(hers) == 3
    for one in hers:
        await world.call("dora", "DELETE", f"/connections/oauth/{one}")
        await reads(world)
        assert (await _list(world)).keys() == {"Dora Zwei", "Max Zwei"}
    for word in ("drei", "vier"):
        assert (await entry_of(world, word))["hidden"] is True


# ------------------------------------------------------------ known, and accepted so


async def test_who_was_hidden_without_a_link_shows_again_as_somebody_new(world: Org) -> None:
    """At the first reading, and with another account (C34, C40): nobody is matched by
    name. The page says that an administrator has to look then."""
    there = await company(world)
    await types(world, name="Hedwig Drei")
    await hides(world, "hedwig")
    assert "Hedwig Drei" not in await _list(world)
    there.users = [user("h-1", "Hedwig Drei"), user("max", "Max Zwei")]
    await reads(world)
    assert "Hedwig Drei" in await _list(world)
    await manages(
        world,
        "PATCH",
        "/entries/{}".format(
            next(
                one["id"]
                for one in (await manages(world, "GET", "/entries?q=hedwig"))["items"]
                if one["source"] == "fetched"
            )
        ),
        {"hidden": True},
    )
    # By the id Microsoft has of her she stays hidden, whatever happens.
    await switches(world, on=False)
    await switches(world, on=True)
    await reads(world)
    assert (await _list(world)).keys() == {"Max Zwei"}
    there.users[0] = user("h-2", "Hedwig Drei")
    await reads(world)
    assert "Hedwig Drei" in await _list(world)


async def test_who_is_a_member_anew_is_seen(world: Org) -> None:
    """A hidden person who was removed and comes back is somebody new (C45). Till then
    nothing shows them, and what was hidden of them stays so."""
    await company(world)
    member = await account(world, ACCOUNT)
    await types(world, **HEDWIG, memberId=str(member))
    await hides(world, "hedwig")
    shown = await _list(world)
    await world.call("adam", "DELETE", f"/members/{member}")
    assert await _list(world) == shown
    await account(world, ACCOUNT)
    assert (await _list(world)).keys() == {*shown, ACCOUNT}
    [kept] = (await manages(world, "GET", "/entries?hidden=true&q=hedwig"))["items"]
    assert kept["name"] == HEDWIG["name"]


async def test_what_was_told_before_stays_in_its_chat(world: Org) -> None:
    """After the hiding, and with the directory off (C38). A new question brings nothing."""
    await company(world)
    await types(world, **HEDWIG)
    chat = await world.asks("ben", [("colleague_find", {"text": "hedwig"})], agent=world.oscar)
    await hides(world, "hedwig")
    await switches(world, on=False)
    world.begin()
    await world.reads_chat("ben", chat)
    assert HEDWIG["name"] in world.everything_the_person_saw()
    await switches(world, on=True)
    assert await _finds(world, "hedwig") == NOTHING


async def test_an_agent_that_works_by_itself_may_name_a_colleague_outside(world: Org) -> None:
    """In a chat of a member's (C36): what holds it back is the approval of what goes out,
    which this agent does not need."""
    await company(world)
    await types(world, **EVA)
    await world.w.release(world.sales, "odoo", {"contacts"})

    def writes(req: Any) -> Any:
        [read] = [str(one.content) for one in req.messages if one.role == "tool"]
        assert EVA["name"] in read
        body = {"model": "res.partner", "record_id": 7, "body": f"Ask {EVA['name']}."}
        return [("post_message", body)]

    await world.asks("ben", FIND, writes)
    [call] = [one for one in world.source.calls if one.tool == "post_message"]
    assert EVA["name"] in call.arguments["body"]


async def test_who_manages_nothing_is_told_by_no_error(world: Org) -> None:
    """Only that they may not, whatever they ask about."""
    await company(world, user(*QUINTUS))
    await nearly_everything(world, "mara")
    entry = (await entry_of(world, "quintus"))["id"]
    await hides(world, "quintus")
    asked: list[tuple[str, str, Any]] = [
        ("GET", "/settings", None),
        ("PUT", "/settings", {"enabled": False}),
        ("POST", "/read", None),
        ("POST", "/accept", {"found": 1}),
        ("GET", "/entries", None),
        ("GET", "/entries?hidden=true", None),
        ("POST", "/entries", {"name": "x"}),
        ("PATCH", f"/entries/{entry}", {"hidden": False}),
        ("DELETE", f"/entries/{entry}", None),
    ]
    answers = set()
    for method, path, body in asked:
        sent = {"json": body} if body is not None else {}
        r = await world.call("mara", method, f"/directory{path}", status=403, **sent)
        answers.add(r.text)
    assert len(answers) == 1, answers
    assert (await entry_of(world, "quintus"))["hidden"] is True
