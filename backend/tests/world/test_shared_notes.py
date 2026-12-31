"""A sentence a member shares out of their own appointments, mails and chats: a note at a
record, of whose origin only the kind is known."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import uuid
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, select, update

from oc8 import models as m
from oc8.apikeys.service import create_api_key
from oc8.auth.principal import PrincipalKind
from oc8.auth.provider import get_identity_provider
from oc8.copilot.profile import offboard_member
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE
from oc8.world import given, notes, read
from oc8.world.tool_schemas import MAP_TOOLS
from tests.connections.helpers import api
from tests.data_rights.rights import ALL_ODOO
from tests.world.chart import Chart, ago
from tests.world.own.test_api import _entry, _source
from tests.world.test_asking import _of
from tests.world.test_note_origin import _begins, _starts
from tests.world.test_notes import BEN, _asked, _corrects, _get, _notes, _stored
from tests.world.test_page_api import ANNA
from tests.world.test_read import _call
from tests.world.test_sight import _agent
from tests.world.test_tools import Through, _in_process, _inside, _run_of, through  # noqa: F401

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

KINDS = ("appointment", "mail", "chat")
WORDS = "They want to cancel"
SUBJECT = "Kündigung Vertrag 4711"
SENDER = "eva@solar21.example"
REFUSED = (422, {"detail": {"code": "no_own_source"}})


async def _share(
    chart: Chart, ref: uuid.UUID, kind: str | None = "mail", who: str = ANNA, **more: Any
) -> Any:
    sent = {"text": WORDS, "sharedFrom": kind, **more}
    return await _asked(chart, "POST", f"/things/{ref}/notes", who, json=sent)


async def _with_a_mail(chart: Chart, *areas: str) -> tuple[uuid.UUID, m.WorldOwnSource]:
    """Anna, who has one mail."""
    anna = await chart.person("anna", *(areas or ("contacts",)))
    of = await _source(chart, anna, feed="mail")
    await _entry(chart, of, SENDER, kind="mail", title=SUBJECT)
    return anna, of


# ------------------------------------------------------------------------- what is shared


async def test_a_sentence_is_shared_with_its_kind(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    await chart.person("ben", "contacts")
    made = await _share(chart, firm)
    assert made.status_code == 201, made.text
    assert (made.json()["sharedFrom"], made.json()["mine"]) == ("mail", True)
    [his] = await _notes(chart, firm, BEN)
    assert his == made.json() | {"mine": False, "mayDelete": False}
    assert (his["text"], his["person"], his["sharedFrom"]) == (WORDS, ANNA, "mail")


async def test_nothing_else_of_the_entry_is_taken_kept_or_said(
    chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    firm = await chart.ref("Solar21")
    anna, of = await _with_a_mail(chart)
    entry = await _entry(chart, of, SENDER, kind="mail", title=SUBJECT)
    more = {"entryId": str(entry), "sourceId": str(of.id), "title": SUBJECT, "sender": SENDER}
    with caplog.at_level(logging.DEBUG):
        made = await _share(chart, firm, **more)
        refused = await _share(chart, firm, "chat", **more)
    assert (made.status_code, refused.status_code) == (201, 422)
    [row] = await _stored(chart)
    kept = {column.name: getattr(row, column.name) for column in m.WorldNote.__table__.columns}
    told = {
        name: value
        for name, value in kept.items()
        if value is not None and name not in ("id", "created_at", "tenant_id")
    }
    place = {name: told.pop(name) for name in ("system_key", "target", "entity", "record_id")}
    assert all(place.values())
    assert told == {"text": WORDS, "by_agent": False, "member_id": anna, "shared_from": "mail"}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        events = await db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action.startswith("world.note"))
        )
        [event] = events.all()
        audits = [json.dumps(one) for one in await db.scalars(select(m.AuditEvent.resource))]
    # Not even that it was shared, or from what.
    assert event.resource == {"note_id": str(row.id)}
    # The sentence itself is for its readers alone.
    assert WORDS not in caplog.text and WORDS not in refused.text
    assert not [one for one in audits if WORDS in one]
    for secret in more.values():
        for place_told in (made.text, refused.text, caplog.text, *audits):
            assert secret not in place_told


@pytest.mark.parametrize("first", [None, "mail", "chat"])
@pytest.mark.parametrize("then", [None, "mail", "chat"])
async def test_the_same_words_again_are_one_note_with_the_origin_last_sent(
    chart: Chart, first: str | None, then: str | None
) -> None:
    firm = await chart.ref("Solar21")
    _, of = await _with_a_mail(chart)
    await _entry(chart, of, kind="chat")
    before = (await _share(chart, firm, first)).json()
    again = await _share(chart, firm, then)
    assert (again.status_code, again.json()) == (201, before | {"sharedFrom": then})
    # What is refused changes nothing.
    assert (await _share(chart, firm, "appointment")).status_code == 422
    assert [one.shared_from for one in await _stored(chart)] == [then]
    assert [one["sharedFrom"] for one in await _notes(chart, firm)] == [then]


async def test_later_the_same_words_are_another_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    first = (await _share(chart, firm)).json()["id"]
    await chart.acme.change(m.WorldNote, uuid.UUID(first), created_at=ago(minutes=10))
    assert (await _share(chart, firm, None)).json()["id"] != first
    assert {one.shared_from for one in await _stored(chart)} == {None, "mail"}


async def test_shared_twice_at_the_same_time_is_one_note(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    write, both = notes.write, asyncio.Barrier(2)

    async def together(*args: Any, **kw: Any) -> Any:
        async with asyncio.timeout(20):
            await both.wait()
        return await write(*args, **kw)

    monkeypatch.setattr(notes, "write", together)
    one, other = await asyncio.gather(_share(chart, firm), _share(chart, firm))
    assert one.status_code == other.status_code == 201 and one.json() == other.json()
    assert [one.shared_from for one in await _stored(chart)] == ["mail"]


async def test_a_shared_sentence_has_the_limits_of_a_note(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    for words in ("", "x" * 1001, "password=Hunter2-Hunter2"):
        refused = await _share(chart, firm, text=words)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "bad_note")
    assert not await _stored(chart)


# --------------------------------------------------------------------- from what of theirs


@pytest.mark.parametrize("kind", KINDS)
async def test_only_a_kind_they_have_an_entry_of(chart: Chart, kind: str) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    # Ben's is no help to Anna.
    await _entry(chart, await _source(chart, ben), kind=kind)
    answers = [await _share(chart, firm, one) for one in KINDS]
    assert [(one.status_code, one.json()) for one in answers] == [REFUSED] * 3
    of = await _source(chart, anna)
    # Connected, and nothing there.
    refused = await _share(chart, firm, kind)
    assert (refused.status_code, refused.json()) == (422, {"detail": {"code": "no_own_entry"}})
    await _entry(chart, of, kind=kind)
    answers = [await _share(chart, firm, one) for one in KINDS]
    assert [one.status_code == 201 for one in answers] == [one == kind for one in KINDS]
    assert len(await _stored(chart)) == 1


@pytest.mark.parametrize("state", ["offered", "filling", "live", "paused", "off"])
@pytest.mark.parametrize("has", ["nothing", "an entry", "a cancelled one", "one long ago"])
async def test_what_their_page_shows_is_the_measure(chart: Chart, state: str, has: str) -> None:
    """A source that is paused still shows what was read of it."""
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    of = await _source(chart, anna, state=state)
    fields: dict[str, Any] = {"kind": "mail", "ends_at": None}
    if has == "one long ago":
        fields["starts_at"] = ago(days=91)
    if has != "nothing":
        await _entry(chart, of, cancelled=has == "a cancelled one", **fields)
    shown = (await _get(chart, "/own/entries?kind=mail"))["entries"]
    assert bool(shown) is (has == "an entry" and state != "off")
    made = await _share(chart, firm)
    assert made.status_code == (201 if shown else 422), made.text


async def test_without_a_source_a_hidden_record_is_answered_like_any(chart: Chart) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await chart.person("anna", "contacts")
    answers = [await _share(chart, one) for one in (firm, order, uuid.uuid4())]
    assert [(one.status_code, one.json()) for one in answers] == [REFUSED] * 3
    ben = await chart.person("ben", "contacts")
    await _entry(chart, await _source(chart, ben), kind="mail")
    answers = [await _share(chart, one, who=BEN) for one in (order, uuid.uuid4())]
    assert [(one.status_code, one.text) for one in answers] == [
        (404, '{"detail":{"code":"nothing_to_see"}}')
    ] * 2
    assert not await _stored(chart)


# -------------------------------------------------------------------- who cannot share


async def test_no_token_but_a_persons_shares(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    sent = {"text": WORDS, "sharedFrom": "mail"}
    tokens: tuple[tuple[PrincipalKind, int], ...] = (
        ("agent", 403),
        ("plugin", 403),
        ("operator", 201),
    )
    for kind, status in tokens:
        token = get_identity_provider().mint(
            tenant_id=chart.acme.tenant,
            subject=ANNA,
            role="org_admin",
            kind=kind,
            scopes=["world:view"],
        )
        async with api() as client:
            got = await client.post(
                f"/api/v1/world/things/{firm}/notes",
                headers={"Authorization": f"Bearer {token}"},
                json=sent,
            )
        assert got.status_code == status, (kind, got.text)
    assert len(await _stored(chart)) == 1


async def test_an_agent_cannot_say_that_its_note_was_shared(
    chart: Chart,
    through: Through,  # noqa: F811
) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    origin = {"shared_from": "mail", "sharedFrom": "mail", "from_their_own": "mail"}
    call = {"ref": str(firm), "text": WORDS, **origin}
    await through(chart, run_id, agent, "world_note", call)
    assert [one.shared_from for one in await _stored(chart)] == [None]
    for tool in MAP_TOOLS:
        assert not origin.keys() & tool.parameters["properties"].keys()


async def test_oscar_shares_nothing_out_of_a_conversation(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    begun = await _begins(chart, "oscar")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, begun)
        oscar = await db.get_one(m.Agent, run.agent_id)
    call = {"ref": str(firm), "text": WORDS, "shared_from": "mail"}
    said = await _in_process(chart, await _starts(chart, begun), oscar, "world_note", call)
    assert said.startswith("ERROR: No note can be written"), said
    assert not await _stored(chart)


# ------------------------------------------------------------------------- who reads it


async def test_whoever_sees_the_record_reads_it_and_nobody_else(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    await _with_a_mail(chart, *ALL_ODOO)
    await chart.person("ben", "contacts")
    note_id = (await _share(chart, order)).json()["id"]
    assert (await _asked(chart, "GET", f"/things/{order}", BEN)).status_code == 404
    refused = await _asked(chart, "DELETE", f"/notes/{note_id}", BEN)
    assert (refused.status_code, refused.json()) == (404, {"detail": {"code": "nothing_to_see"}})
    agent = await _agent(chart, *ALL_ODOO)
    await chart.acme.release_agent(agent, "odoo", {"contacts", "sales"}, None)
    async with chart.asks(OUTSIDE, agent) as (db, sight):
        thing = await read.view(db, sight, order)
        assert thing is not None and (thing.notes, thing.more_notes) == ([], False)


async def test_agents_read_from_what_it_was_shared(
    chart: Chart,
    through: Through,  # noqa: F811
) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    await _share(chart, firm)
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    [note] = _inside(await through(chart, run_id, agent, "world_look", {"ref": str(firm)}))["notes"]
    assert (note["note"], note["by_person"]) == (WORDS, ANNA)
    assert note["shared_out_of"] == "a mail of their own"


async def test_after_leaving_the_sentence_stays_without_a_name(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart)
    ben = await chart.person("ben", "contacts")
    await _share(chart, firm)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        (await db.get_one(m.OrgMember, anna)).deleted_at = dt.datetime.now(dt.UTC)
        await offboard_member(db, tenant_id=chart.acme.tenant, member_id=anna)
    [note] = await _notes(chart, firm, BEN)
    assert (note["text"], note["person"], note["sharedFrom"]) == (WORDS, None, "mail")
    agent = await _agent(chart, *ALL_ODOO)
    run_id = await _run_of(chart, agent, **_of(AUTOMATIC))
    seen = await _in_process(chart, run_id, agent, "world_look", {"ref": str(firm)})
    assert _inside(seen)["notes"][0]["by_person"] == "a person" and ANNA not in seen
    # Who may correct the overview can still take it away.
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", BEN)).status_code == 403
    await _corrects(chart, ben)
    assert (await _asked(chart, "DELETE", f"/notes/{note['id']}", BEN)).status_code == 204
    assert not await _stored(chart)


async def test_it_stays_when_the_mailbox_is_disconnected(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    _, of = await _with_a_mail(chart)
    await _share(chart, firm)
    assert (await _asked(chart, "POST", f"/own/sources/{of.id}/off", ANNA)).status_code == 200
    [note] = await _notes(chart, firm)
    assert (note["sharedFrom"], note["mayDelete"]) == ("mail", True)
    assert (await _share(chart, firm, text="Another")).status_code == 422


# ----------------------------------------------------------------------- taking it back


async def test_taken_back_it_is_gone_from_the_page_the_tools_and_what_a_run_is_given(
    chart: Chart,
    through: Through,  # noqa: F811
) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    ben = await chart.person("ben", "contacts")
    note_id = (await _share(chart, firm)).json()["id"]
    agent = await _agent(chart, *ALL_ODOO)
    chat = await _run_of(chart, agent, ben)
    context = {given.THING_KEY: str(firm), "originating_operator": BEN, "on_behalf_of": str(ben)}

    async def told() -> list[bool]:
        started = await _run_of(chart, agent, source="manual", context=context)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            text = await given.given_text(db, await db.get_one(m.AgentRun, started))
        assert text is not None and "Solar21" in text
        looked = await through(chart, chat, agent, "world_look", {"ref": str(firm)})
        assert _inside(looked)["name"] == "Solar21"
        page = json.dumps(await _get(chart, f"/things/{firm}", BEN))
        assert ("a mail of their own" in text) is (WORDS in text)
        return [WORDS in one for one in (page, looked, text)]

    assert await told() == [True] * 3
    assert (await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)).status_code == 204
    assert await told() == [False] * 3


async def test_a_second_press_and_taking_back_at_the_same_time(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The press has found the note, with another origin, when it is taken back."""
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    note_id = (await _share(chart, firm, None)).json()["id"]
    the_same, back = notes._the_same, list[asyncio.Task[Any]]()

    async def then_taken_back(*args: Any) -> Any:
        found = await the_same(*args)
        back.append(asyncio.create_task(_asked(chart, "DELETE", f"/notes/{note_id}", ANNA)))
        await asyncio.wait(back, timeout=2)
        return found

    monkeypatch.setattr(notes, "_the_same", then_taken_back)
    again = await _share(chart, firm)
    assert (again.status_code, again.json()["id"]) == (201, note_id)
    assert (await back[0]).status_code == 204
    assert not await _stored(chart)


async def test_a_press_while_it_is_being_taken_back_is_a_new_note(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    note_id = (await _share(chart, firm, None)).json()["id"]
    remove, again = notes.remove, list[asyncio.Task[Any]]()

    async def then_pressed(db: Any, *args: Any, **kw: Any) -> None:
        await remove(db, *args, **kw)
        await db.flush()
        again.append(asyncio.create_task(_share(chart, firm)))
        await asyncio.wait(again, timeout=2)

    monkeypatch.setattr(notes, "remove", then_pressed)
    assert (await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)).status_code == 204
    made = await again[0]
    assert made.status_code == 201 and made.json()["id"] != note_id
    assert [(str(one.id), one.shared_from) for one in await _stored(chart)] == [
        (made.json()["id"], "mail")
    ]


async def test_the_author_takes_it_back_without_seeing_the_record(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    ben = await chart.person("ben", "contacts")
    await _corrects(chart, ben)
    note_id = (await _share(chart, firm)).json()["id"]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.DataAreaRelease))
    assert (await _asked(chart, "GET", f"/things/{firm}", ANNA)).status_code == 404
    # Who may correct the overview has to see the record.
    assert (await _asked(chart, "DELETE", f"/notes/{note_id}", BEN)).status_code == 404
    assert (await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)).status_code == 204
    async with chart.acme.app_session(chart.acme.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.WorldNote)) == 0


# ----------------------------------------------------------------- what they have shared


async def _mine(chart: Chart, who: str = ANNA, cursor: str | None = None) -> dict[str, Any]:
    params = {} if cursor is None else {"cursor": cursor}
    got = await _asked(chart, "GET", "/notes/mine", who, params=params)
    assert got.status_code == 200, got.text
    assert got.headers["Cache-Control"] == "no-store"
    answer: dict[str, Any] = got.json()
    return answer


async def test_a_list_of_what_they_shared(chart: Chart) -> None:
    firm, order = await chart.ref("Solar21"), await chart.ref("S1", "sale.order")
    await _with_a_mail(chart, *ALL_ODOO)
    first = (await _share(chart, firm, text="first")).json()
    second = (await _share(chart, order, text="second")).json()
    await _share(chart, firm, None, text="an ordinary note")
    told = await _mine(chart)
    assert told["cursor"] is None
    assert [one.pop("thing")["name"] for one in told["notes"]] == ["S1", "Solar21"]
    assert told["notes"] == [
        {"id": one["id"], "text": one["text"], "sharedFrom": "mail", "createdAt": one["at"]}
        for one in (second, first)
    ]


async def test_nobody_elses_is_in_it(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart, *ALL_ODOO)
    ben = await chart.person("ben", *ALL_ODOO)
    await _corrects(chart, ben)
    await _share(chart, firm)
    nothing: dict[str, Any] = {"notes": [], "cursor": None}
    assert await _mine(chart, BEN) == nothing
    named = {"memberId": str(anna), "member_id": str(anna)}
    for who, role in ((BEN, "org_admin"), ("nobody@acme.test", "org_admin")):
        got = await _call(chart, "GET", "/notes/mine", who, role, params=named)
        assert (got.status_code, got.json()) == (200, nothing)


async def test_a_key_for_the_outside_opens_it_not(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart)
    await _share(chart, firm)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        _, key = await create_api_key(
            db, tenant_id=chart.acme.tenant, member_id=anna, name="Anna's"
        )
    async with api() as client:
        got = await client.get(
            "/api/v1/world/notes/mine", headers={"Authorization": f"Bearer {key}"}
        )
    assert got.status_code == 401 and WORDS not in got.text


async def test_hidden_and_gone_are_alike_and_each_can_be_taken_back(chart: Chart) -> None:
    hidden, gone = await chart.ref("S1", "sale.order"), await chart.ref("Moon22")
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart, *ALL_ODOO)
    for ref in (hidden, gone, firm):
        assert (await _share(chart, ref)).status_code == 201
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.WorldRef).where(m.WorldRef.id == gone))
        await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "sales"))
    told = (await _mine(chart))["notes"]
    assert [one["thing"] and one["thing"]["name"] for one in told] == ["Solar21", None, None]
    assert told[1].keys() == told[2].keys()
    assert "S1" not in json.dumps(told) and "Moon22" not in json.dumps(told)
    for one in told:
        back = await _asked(chart, "DELETE", f"/notes/{one['id']}", ANNA)
        assert back.status_code == 204
    assert (await _mine(chart))["notes"] == [] and not await _stored(chart)


async def test_the_list_goes_on_page_by_page(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(read, "MOST_NOTES", 2)
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    for n in range(5):
        assert (await _share(chart, firm, text=f"n{n}")).status_code == 201
    # At one and the same time: the id decides.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.WorldNote).values(created_at=ago(minutes=1)))
    pages, cursor = [], None
    while True:
        told = await _mine(chart, cursor=cursor)
        pages.append([one["id"] for one in told["notes"]])
        if (cursor := told["cursor"]) is None:
            break
    assert [len(page) for page in pages] == [2, 2, 1]
    ids = [str(one.id) for one in await _stored(chart)]
    assert [one for page in pages for one in page] == ids[::-1]
    # Another's cursor is none.
    await chart.person("ben", "contacts")
    first = (await _mine(chart))["cursor"]
    got = await _asked(chart, "GET", "/notes/mine", BEN, params={"cursor": first})
    assert (got.status_code, got.json()["detail"]["code"]) == (422, "bad_cursor")


# -------------------------------------------------- one's own words need no right to the map


async def _loses_the_right(chart: Chart, member_id: uuid.UUID) -> None:
    role = m.Role(tenant_id=chart.acme.tenant, name="No overview", builtin=False)
    await chart.add(role)
    await chart.acme.change(m.OrgMember, member_id, role_id=role.id)


async def test_without_the_right_to_the_overview_they_take_back_what_they_wrote(
    chart: Chart,
) -> None:
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart)
    await chart.person("ben", "contacts")
    shared = (await _share(chart, firm)).json()["id"]
    plain = (await _share(chart, firm, None, text="an ordinary note")).json()["id"]
    bens = (await _share(chart, firm, None, who=BEN)).json()["id"]
    await _loses_the_right(chart, anna)
    assert (await _asked(chart, "GET", f"/things/{firm}", ANNA)).status_code == 403
    assert (await _share(chart, firm, text="more")).status_code == 403
    # Of the record there is nothing, though a release would show it.
    [told] = (await _mine(chart))["notes"]
    assert (told["id"], told["text"], told["thing"]) == (shared, WORDS, None)
    assert "Solar21" not in json.dumps(told)
    refused = [
        await _asked(chart, "DELETE", f"/notes/{one}", ANNA) for one in (bens, str(uuid.uuid4()))
    ]
    assert {(one.status_code, one.text) for one in refused} == {
        (404, '{"detail":{"code":"nothing_to_see"}}')
    }
    for one in (shared, plain):
        assert (await _asked(chart, "DELETE", f"/notes/{one}", ANNA)).status_code == 204
    assert [str(one.id) for one in await _stored(chart)] == [bens]


async def test_no_token_but_a_persons_takes_back(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    await _with_a_mail(chart)
    note_id = (await _share(chart, firm)).json()["id"]
    for kind, status in (("agent", 403), ("plugin", 404)):
        for method, path in (("GET", "mine"), ("DELETE", note_id)):
            token = get_identity_provider().mint(
                tenant_id=chart.acme.tenant,
                subject=ANNA,
                role="org_admin",
                kind=cast(PrincipalKind, kind),
                scopes=["world:view"],
            )
            async with api() as client:
                got = await client.request(
                    method,
                    f"/api/v1/world/notes/{path}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            assert got.status_code == status and WORDS not in got.text, (kind, method)
    assert len(await _stored(chart)) == 1


async def test_who_was_removed_reaches_neither(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart)
    note_id = (await _share(chart, firm)).json()["id"]
    # A sign-in counts from the second after the removal: theirs passes that door here.
    left = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=2)
    await chart.acme.change(m.OrgMember, anna, deleted_at=left)
    assert await _mine(chart) == {"notes": [], "cursor": None}
    gone = await _asked(chart, "DELETE", f"/notes/{note_id}", ANNA)
    assert (gone.status_code, gone.json()) == (404, {"detail": {"code": "nothing_to_see"}})
    assert len(await _stored(chart)) == 1


async def test_taking_back_ones_own_waits_for_no_question(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an own login so many questions are answered at once. This asks no system."""
    firm = await chart.ref("Solar21")
    anna, _ = await _with_a_mail(chart)
    await chart.acme.credential(owner=anna)
    await chart.person("ben", "contacts")
    mine = (await _share(chart, firm)).json()["id"]
    bens = (await _share(chart, firm, None, who=BEN)).json()["id"]
    monkeypatch.setattr("oc8.world.asking.QUESTIONS_AT_ONCE", 0)
    # Of others' it says no more than before.
    for one in (bens, str(uuid.uuid4())):
        refused = await _asked(chart, "DELETE", f"/notes/{one}", ANNA)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (429, "too_many_queries")
    assert (await _asked(chart, "DELETE", f"/notes/{mine}", ANNA)).status_code == 204
    assert [str(one.id) for one in await _stored(chart)] == [bens]
