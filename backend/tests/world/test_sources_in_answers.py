"""The source at the sentence: a record a tool gave has a number, the answer cites it, and
whoever reads the answer finds the record behind it if they may see it."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, Final

import pytest
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent import mcp_pool
from oc8.agent.control_tools import WEB_SEARCH_HITS_KEY
from oc8.chat.port import get_messages
from oc8.chat.service import record_assistant_reply
from oc8.chat.turn_context import transcript_lines
from oc8.data_rights.asker import OUTSIDE, UNIDENTIFIED
from oc8.data_rights.decide import DataCheck, entries_read
from oc8.data_rights.touched import AREAS_KEY, PRIVATE_WORDS, take_over_private_words
from oc8.modelrouter import ToolCall
from oc8.records import sources
from oc8.records.sources import Source, give_numbers, in_words, record_key, run_sources
from oc8.runtime.run_context import merge_context
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers
from tests.data_rights.gates import GATES
from tests.data_rights.rights import World, custom, in_days
from tests.world.test_overview import FIRM, PARTNER, Desk
from tests.world.test_touches import INVOICE, READ

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

CITE: Final = re.compile(r'"oc8_cite": ?"\[(\d+)\]"')
HOST: Final = "https://odoo.acme.test"
#: Of no connected system: a link to one is checked against the links oc8 gave out.
PAGES: Final = "https://pages.test"
SOLAR: Final = f"{HOST}/web#id=1&model=res.partner&view_type=form"
HIT: Final = {"n": 1, "title": "Prices", "url": "https://prices.test/a", "snippet": "up"}
#: Of a run: its own record, which has each call as the model made it.
RECORD: Final = ("record_sources", "transcript", "harness", "toolCalls")
INTERNAL: Final = ("data_areas", "data_areas_read_by", "record_sources", "odoo_mcp")


def _cites(answer: str) -> list[int]:
    return [int(n) for n in CITE.findall(answer)]


def _bodies(*records: dict[str, Any]) -> str:
    return json.dumps({"records": list(records)})


class Citing(Desk):
    async def open(self, **fields: Any) -> None:
        await super().open(**fields)
        async with self.world.app_session(self.world.tenant) as db:
            conn = await db.get_one(m.McpConnection, self.conn.id)
            env = {**conn.config.get("env", {}), "ODOO_URL": HOST}
            conn.config = {**conn.config, "env": env}

    async def has(self, **context: Any) -> None:
        async with self.world.app_session(self.world.tenant) as db:
            await merge_context(db, await db.get_one(m.AgentRun, self.run_id), context)

    async def answers(self, text: str) -> uuid.UUID:
        """The chat gets this as the run's answer."""
        async with self.world.app_session(self.world.tenant) as db:
            run = await db.get_one(m.AgentRun, self.run_id)
            await record_assistant_reply(db, run=run, output=text)
        [reply] = [row for row in await self.rows(m.ChatMessage) if row.run_id == self.run_id]
        return reply.id

    async def leg_for(self, kind: str, **stamp: Any) -> None:
        """The next leg is of a run with this asker."""
        await self.world.change(m.AgentRun, self.run_id, state="done")
        asker = {"kind": kind, "member_id": None, "outside": False, **stamp}
        source = "cron" if kind == "automatic" else "webhook"
        self.run_id = await self.new_run(source=source, context={"asker": asker})

    async def session(self) -> uuid.UUID:
        return uuid.UUID((await self.run()).context["chat_session_id"])

    async def shown(self, who: str = "anna@acme.test") -> dict[str, Any]:
        """The answer as the chat's page gets it."""
        path = f"/api/v1/chat/sessions/{await self.session()}/messages"
        async with api() as c:
            r = await c.get(path, headers=headers(self.world.tenant, who, "org_admin"))
        assert r.status_code == 200, r.text
        [reply] = [one for one in r.json() if one["role"] == "assistant"]
        assert not any(word in r.text for word in INTERNAL)
        return dict(reply)

    async def exported(self, kind: str) -> str:
        path = f"/api/v1/chat/sessions/{await self.session()}/export?format={kind}"
        async with api() as c:
            who = headers(self.world.tenant, "anna@acme.test", "org_admin")
            r = await c.get(path, headers=who)
        assert r.status_code == 200, r.text
        return r.text


def _items(message: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for part in message["parts"] or []
        if part["type"] == "sources"
        for item in part["items"]
    ]


async def _desk(
    kind: str, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Citing]:
    await mcp_pool.close_all()
    yield Citing(kind, World(app_session), monkeypatch)
    await mcp_pool.close_all()


@pytest.fixture(params=GATES)
async def nora(
    request: pytest.FixtureRequest, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Citing]:
    async for desk in _desk(request.param, app_session, monkeypatch):
        yield desk


@pytest.fixture
async def desk(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Citing]:
    async for one in _desk("engine", app_session, monkeypatch):
        yield one


# ------------------------------------------------------------------- a number per record


async def test_each_record_a_system_gives_has_its_own_number(nora: Citing) -> None:
    await nora.open()
    first = await nora.reads()
    assert _cites(first) == [1]
    # How to cite is oc8's word, so it stands outside of what the system said.
    assert "cite each record" in first.split("</external>")[1]
    await nora.goes_on()
    nora.bridge.answer = _bodies({"id": 7, "name": "INV-7"}, {"id": 8, "name": "INV-8"})
    listed = await nora.call("search_records", {"model": INVOICE, "fields": ["name"]})
    assert _cites(listed.text) == [2, 3]
    await nora.goes_on()
    nora.bridge.answer = json.dumps({"record": {"id": 1, "email": "a@solar.test"}})
    assert _cites(await nora.reads(fields=["email"])) == [1]


async def test_the_map_and_the_system_name_a_record_alike(nora: Citing) -> None:
    await nora.open()
    seen = await nora.call("world_look", {"ref": str(nora.firm)})
    numbers = _cites(seen.text)
    # The firm, its three invoices and its order; some of them twice.
    assert sorted(set(numbers)) == [1, 2, 3, 4, 5] and numbers[0] == 1
    assert "never in files, records" in seen.text
    await nora.goes_on()
    assert _cites(await nora.reads()) == [1]


def test_a_key_names_the_system_its_database_the_kind_and_the_id() -> None:
    parts = ("odoo", "first", "contact", "1")
    keys = {record_key(*parts[:n], "x", *parts[n + 1 :]) for n in range(4)}
    assert len(keys | {record_key(*parts)}) == 5


async def test_one_id_in_two_kinds_or_two_databases_is_no_one_record(nora: Citing) -> None:
    await nora.open()
    assert _cites(await nora.reads()) == [1]
    await nora.goes_on()
    nora.bridge.answer = json.dumps({"record": {"id": 1, "name": "INV-1"}})
    seen = await nora.call("get_record", {**READ, "record_id": 1})
    assert _cites(seen.text) == [2]
    await nora.goes_on()
    async with nora.world.app_session(nora.world.tenant) as db:
        login = await db.get_one(m.Credential, nora.org_login)
        login.field_values = {**login.field_values, "database": "second"}
    nora.bridge.answer = json.dumps({"record": {"id": 1, "name": "Solaris GmbH"}})
    assert _cites(await nora.reads()) == [3]
    named = {one["n"]: one["title"] for one in (await nora.run()).context["record_sources"]}
    assert named == {1: "Solar21", 2: "INV-1", 3: "Solaris GmbH"}


async def test_a_record_takes_its_name_once_it_is_known(desk: Citing) -> None:
    await desk.open()

    async def reads(name: str, *entries: str, named: bool = True) -> str:
        source = Source("k", name, "", "odoo", frozenset(entries), named)
        async with desk.world.app_session(desk.world.tenant) as db:
            run = await db.get_one(m.AgentRun, desk.run_id)
            assert await give_numbers(db, run, [source]) == {"k": 1}
        [one] = (await desk.run()).context["record_sources"]
        return str(one["title"])

    assert await reads("Contact #1", "a", named=False) == "Contact #1"
    # Read on other rights, as an own login: not for all who may see the source.
    assert await reads("Private", "a", "b") == "Contact #1"
    assert await reads("Solar21", "a") == "Solar21"
    assert await reads("Contact #1", "a", named=False) == "Solar21"
    assert await reads("Another", "a") == "Solar21"


async def test_numbers_go_on_after_the_web_hits(nora: Citing) -> None:
    await nora.open()
    await nora.has(**{WEB_SEARCH_HITS_KEY: [HIT]})
    assert _cites(await nora.reads()) == [2]
    await nora.answers("Prices rise [1], and Solar21 pays [2].")
    items = _items(await nora.shown())
    assert [(item["n"], item["kind"]) for item in items] == [(1, "web"), (2, "record")]


async def test_a_held_call_numbers_its_records_too(nora: Citing) -> None:
    await nora.open()
    nora.bridge.answer = json.dumps({"success": True, "record": {"id": 1, "name": "Solar21"}})
    answer = await nora.held("create_record", {"model": PARTNER, "values": {"name": "Solar21"}})
    if nora.kind != "gateway":
        assert _cites(answer.replace("\\", "")) == [1]
        assert len((await nora.run()).context["record_sources"]) == 1


async def test_a_system_can_give_no_number(nora: Citing) -> None:
    await nora.open()
    await nora.has(**{WEB_SEARCH_HITS_KEY: [HIT]})
    nora.bridge.answer = _bodies(
        {"name": "no id", "oc8_url": SOLAR + "9", "oc8_cite": "[1]"},
        *({"id": id_, "name": f"P{id_}", "oc8_cite": "[1]"} for id_ in range(1, 15)),
    )
    listed = await nora.call("search_records", {"model": PARTNER, "fields": ["name"]})
    assert _cites(listed.text) == list(range(2, 2 + sources.MOST_PER_ANSWER))
    # Nor one to an address that is not oc8's.
    known = (await nora.run()).context["record_sources"]
    assert [one["title"] for one in known] == [f"P{n}" for n in range(1, 11)]


async def test_a_long_list_hardly_grows(nora: Citing, monkeypatch: pytest.MonkeyPatch) -> None:
    await nora.open()
    nora.bridge.answer = _bodies(*({"id": id_, "name": f"P{id_}"} for id_ in range(1, 101)))
    ask = "search_records", {"model": PARTNER, "fields": ["name"], "limit": 100}
    with monkeypatch.context() as patch:
        patch.setattr(sources, "MOST_PER_ANSWER", 0)
        plain = len((await nora.call(*ask)).text)
    await nora.goes_on()
    listed = (await nora.call("search_records", {**ask[1], "limit": 101})).text
    assert len(_cites(listed)) <= sources.MOST_PER_ANSWER
    assert "cite each record" in listed and len(listed) - plain <= 320


async def test_two_calls_at_once_get_two_numbers(desk: Citing) -> None:
    await desk.open()

    async def gives(name: str) -> dict[str, int]:
        async with desk.world.app_session(desk.world.tenant) as db:
            run = await db.get_one(m.AgentRun, desk.run_id)
            return await give_numbers(db, run, [Source(name, name, "", "odoo", frozenset())])

    found = [one for some in await asyncio.gather(*map(gives, "abcd")) for one in some.items()]
    assert sorted(n for _, n in found) == [1, 2, 3, 4]
    assert await gives("a") == {"a": dict(found)["a"]}


async def test_the_web_always_has_numbers_left(desk: Citing) -> None:
    from oc8.agent.control_tools import MAX_WEB_SEARCHES_PER_RUN
    from oc8.websearch.providers import MAX_RESULTS

    await desk.open()
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, desk.run_id)
        given: dict[str, int] = {}
        for i in range(0, 80, 5):
            some = [Source(str(k), str(k), "", "odoo", frozenset()) for k in range(i, i + 5)]
            given |= await give_numbers(db, run, some)
        assert len(set(given.values())) == len(given)
        assert max(given.values()) + MAX_WEB_SEARCHES_PER_RUN * MAX_RESULTS == 99


# ---------------------------------------------------------------- in the answer of a chat


async def test_only_what_is_cited_is_listed(nora: Citing) -> None:
    await nora.open()
    nora.bridge.answer = _bodies(*({"id": id_, "name": f"P{id_}"} for id_ in (1, 2, 3)))
    await nora.call("search_records", {"model": PARTNER, "fields": ["name"]})
    text = "P1 is new [1], in code `x[2]`, a link [3](https://a.test), and who knows [44]."
    await nora.answers(text)
    shown = await nora.shown()
    item = {"n": 1, "title": "P1", "url": SOLAR, "kind": "record", "system": "odoo"}
    assert shown["parts"] == [{"type": "sources", "items": [item]}]
    assert shown["content"] == text


async def test_an_answer_that_cites_nothing_loses_nothing(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    text = f"[Solar21]({SOLAR}) is a customer."
    await nora.answers(text)
    shown = await nora.shown()
    assert (shown["content"], shown["parts"]) == (text, None)


async def test_a_record_without_an_address_shows_its_system_and_name(desk: Citing) -> None:
    await desk.open()
    async with desk.world.app_session(desk.world.tenant) as db:
        conn = await db.get_one(m.McpConnection, desk.conn.id)
        conn.config = {**conn.config, "env": {}}
    seen = (await desk.call("world_look", {"ref": str(desk.firm)})).text
    assert "oc8_url" not in seen and _cites(seen)
    await desk.answers("A customer [1].")
    [item] = _items(await desk.shown())
    assert item == {"n": 1, "title": "Solar21", "url": "", "kind": "record", "system": "odoo"}
    items = run_sources((await desk.run()).context)
    assert in_words("A customer [1].", items) == "A customer (odoo)."
    assert in_words("A customer [1].", items, "name") == "A customer (odoo, Solar21)."


async def test_a_later_answer_of_the_run_gets_no_number_twice(desk: Citing) -> None:
    await desk.open()
    await desk.reads()
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, desk.run_id)
        await give_numbers(db, run, [Source("b", "b", "", "odoo", frozenset())])
        # The answer takes the hits off the run.
        hits = {WEB_SEARCH_HITS_KEY: [{**HIT, "n": 3}], "last_source_number": 3}
        await merge_context(db, run, hits)
        await record_assistant_reply(db, run=run, output="Up [3].")
        assert await give_numbers(db, run, [Source("c", "c", "", "odoo", frozenset())]) == {"c": 4}


# ----------------------------------------------------------------------- who may see it


async def _nowhere(nora: Citing, name: str) -> None:
    """The text is there, and of the source nothing."""
    shown = await nora.shown()
    assert "It is a customer" in shown["content"] and not _items(shown)
    async with nora.world.app_session(nora.world.tenant) as db:
        member = await db.get_one(m.OrgMember, nora.anna)
        told = await get_messages(db, member=member, session_id=await nora.session())
    assert told is not None and name not in repr(told) and "data_areas" not in repr(told)
    for kind in ("md", "json"):
        text = await nora.exported(kind)
        assert "It is a customer" in text and name not in text and HOST not in text


async def test_whoever_may_see_the_record_has_it_everywhere(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.answers("It is a customer [1].")
    assert [item["title"] for item in _items(await nora.shown())] == ["Solar21"]
    async with nora.world.app_session(nora.world.tenant) as db:
        member = await db.get_one(m.OrgMember, nora.anna)
        told = await get_messages(db, member=member, session_id=await nora.session())
    assert told is not None and "Solar21" in repr(told)
    assert not any(word in repr(told) for word in INTERNAL)
    for kind in ("md", "json"):
        text = await nora.exported(kind)
        assert "Solar21" in text and SOLAR in text and "data_areas" not in text


async def test_whoever_may_not_see_it_any_more_finds_neither_item_nor_title(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.answers("It is a customer [1].")
    await nora.releases_only("accounting")
    await _nowhere(nora, "Solar21")


async def test_of_two_sources_each_is_judged_by_its_own_area(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.goes_on()
    nora.bridge.answer = json.dumps({"record": {"id": 7, "name": "INV-7"}})
    await nora.call("get_record", READ)
    await nora.answers("It is a customer [1] with an invoice [2].")
    await nora.releases_only("contacts")
    assert [item["title"] for item in _items(await nora.shown())] == ["Solar21"]


async def test_what_the_map_gave_is_judged_by_the_records_area(desk: Citing) -> None:
    await desk.open()
    await desk.call("world_look", {"ref": str(desk.firm)})
    known = {one["title"]: one["n"] for one in (await desk.run()).context["record_sources"]}
    await desk.answers(f"It is a customer [{known['Solar21']}] and owes [{known['INV-71']}].")
    await desk.releases_only("contacts")
    assert [item["title"] for item in _items(await desk.shown())] == ["Solar21"]


@pytest.mark.parametrize("released", ["contacts", "accounting"])
async def test_the_live_page_shows_what_the_chat_shows(desk: Citing, released: str) -> None:
    await desk.open()
    async with desk.world.app_session(desk.world.tenant) as db:
        session = await db.get_one(m.ChatSession, await desk.session())
        session.kind = "live"
    await desk.reads()
    await desk.answers("It is a customer [1].")
    await desk.releases_only(released)
    async with api() as c:
        r = await c.get(
            f"/api/v1/agents/{desk.agent.id}/live",
            headers=headers(desk.world.tenant, "anna@acme.test", "org_admin"),
        )
    assert r.status_code == 200, r.text
    [reply] = [item["message"] for item in r.json()["items"] if item["message"]]
    titles = [item["title"] for item in _items(reply)]
    assert titles == (["Solar21"] if released == "contacts" else [])
    assert "record_sources" not in r.text and "data_areas" not in r.text


async def test_a_source_without_its_mark_is_shown_to_nobody(desk: Citing) -> None:
    await desk.open()
    await desk.reads()
    reply = await desk.answers("It is a customer [1].")
    async with desk.world.app_session(desk.world.tenant) as db:
        item = {"n": 1, "title": "Solar21", "url": SOLAR, "kind": "record", "system": "odoo"}
        parts = [{"type": "sources", "items": [item]}]
        await db.execute(update(m.ChatMessage).where(m.ChatMessage.id == reply).values(parts=parts))
    await _nowhere(desk, "Solar21")


async def test_what_nobody_can_place_has_no_number() -> None:
    conn = m.McpConnection(name="odoo", config={}, tenant_id=uuid.uuid4())
    fine = DataCheck(reads_data=True, areas=frozenset({"sales"}))
    assert entries_read(conn, DataCheck(refusal="no")) is None
    assert entries_read(conn, DataCheck(no_login=True)) is None
    assert entries_read(conn, DataCheck(reads_data=True, conversation="read")) is None
    assert [one.rsplit(":", 1)[1] for one in entries_read(conn, fine) or ()] == ["sales"]
    own = uuid.uuid4()
    [entry] = entries_read(conn, DataCheck(reads_data=True, login_owner=own)) or ()
    assert entry.endswith(f":member:{own}")
    [entry] = entries_read(conn, DataCheck(reads_data=True)) or ()
    assert entry.endswith(":?")
    assert OUTSIDE != UNIDENTIFIED and entries_read(custom(uuid.uuid4()), DataCheck()) is None


# -------------------------------------------------------------- where there are no parts


def _source(n: int, title: str, *entries: str) -> dict[str, Any]:
    named = {"n": n, "key": title, "title": title, "url": f"{PAGES}/{title}", "system": "odoo"}
    return {**named, "data_areas": list(entries)}


@pytest.mark.parametrize("one_to_one", [True, False, None])
async def test_a_run_and_a_messenger_get_the_link_behind_the_statement(
    desk: Citing, monkeypatch: pytest.MonkeyPatch, one_to_one: bool | None
) -> None:
    """A messenger only where nobody but the person reads it."""
    sent: list[str] = []

    async def tell(*, text: str, **_: Any) -> None:
        sent.append(text)

    async def channels(*_: Any, **__: Any) -> dict[str, Any]:
        there = SimpleNamespace(one_to_one=one_to_one)
        return {"telegram": SimpleNamespace() if one_to_one is None else there}

    monkeypatch.setattr("oc8.runtime.executor._tell_channel", tell)
    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", channels)
    await desk.open()
    await desk.has(chat_channel="telegram", chat_channel_external_id="7")
    desk.says = "It is a customer [1], they say [9]."
    call = ToolCall(id="c", name="get_record", arguments=dict(FIRM))
    assert await desk.executed([call]) == "done"
    worded = f"It is a customer ([odoo]({SOLAR})), they say [9]."
    assert (await desk.run()).context["output"] == worded
    assert sent == [worded if one_to_one else "It is a customer, they say [9]."]
    shown = await desk.shown()
    assert shown["content"] == desk.says and [one["n"] for one in _items(shown)] == [1]
    told = [row.message + str(row.detail) for row in await desk.rows(m.ActivityEvent)]
    assert not any("[1]" in one or "Solar21" in one for one in told)


@pytest.mark.parametrize("who", ["outside", "nobody known"])
async def test_somebody_outside_gets_neither_the_number_nor_what_it_stands_for(
    desk: Citing, who: str
) -> None:
    await desk.open()
    await desk.leg_for("unidentified", outside=who == "outside")
    hits = [{**HIT, "n": 2}]
    await desk.has(
        record_sources=[_source(1, "Solar21", desk.entry("contacts"))], web_search_hits=hits
    )
    desk.says = "It is paid [1], and prices are up [2]."
    assert await desk.executed() == "done"
    assert (await desk.run()).context["output"] == "It is paid, and prices are up."


async def test_a_member_gets_the_links_they_may_see(desk: Citing) -> None:
    await desk.open()
    unmarked = {name: v for name, v in _source(3, "P3").items() if name != "data_areas"}
    given = [
        _source(1, "P1", desk.entry("contacts")),
        _source(2, "P2", desk.entry("accounting")),
        unmarked,
    ]
    await desk.has(record_sources=given, web_search_hits=[{**HIT, "n": 4}])
    await desk.releases_only("contacts")
    desk.says = "One [1], two [2], three [3], four [4]."
    assert await desk.executed() == "done"
    output = (await desk.run()).context["output"]
    worded = f"One ([odoo]({PAGES}/P1)), two, three, four ([prices.test](https://prices.test/a))."
    assert output == worded


async def test_where_that_cannot_be_told_nothing_is_named(
    desk: Citing, monkeypatch: pytest.MonkeyPatch
) -> None:
    await desk.open()
    await desk.has(record_sources=[_source(1, "P1", desk.entry("contacts"))])

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("SECRET-1")

    monkeypatch.setattr("oc8.data_rights.results.seen_entries", broken)
    desk.says = "One [1]."
    assert await desk.executed() == "done"
    assert (await desk.run()).context["output"] == "One."


async def test_a_link_that_oc8_never_gave_out_is_none_here_either(desk: Citing) -> None:
    await desk.open()
    foreign = _source(1, "P1", desk.entry("contacts")) | {"url": f"{HOST}/web#id=99"}
    await desk.has(record_sources=[foreign])
    desk.says = "One [1]."
    assert await desk.executed() == "done"
    output = (await desk.run()).context["output"]
    assert output.startswith("One (") and HOST not in output


async def test_while_its_agent_is_in_review_a_source_is_shown_as_before(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.answers("It is a customer [1].")
    await nora.releases_only("accounting")
    await nora.world.change(m.Agent, nora.agent.id, data_rights_review_until=in_days(3))
    assert [item["title"] for item in _items(await nora.shown())] == ["Solar21"]
    await nora.world.change(m.Agent, nora.agent.id, data_rights_review_until=in_days(-1))
    assert not _items(await nora.shown())


async def test_private_words_hide_no_source(desk: Citing) -> None:
    """They are of no area that somebody could lack."""
    await desk.open()
    await desk.reads()
    async with desk.world.app_session(desk.world.tenant) as db:
        await take_over_private_words(db, await db.get_one(m.AgentRun, desk.run_id))
    [one] = (await desk.run()).context["record_sources"]
    await desk.has(record_sources=[{**one, AREAS_KEY: [*one[AREAS_KEY], PRIVATE_WORDS]}])
    await desk.answers("It is a customer [1].")
    assert [item["title"] for item in _items(await desk.shown())] == ["Solar21"]
    async with desk.world.app_session(desk.world.tenant) as db:
        run = await db.get_one(m.AgentRun, desk.run_id)
        assert await sources.worded(db, run, "Paid [1].") == f"Paid ([odoo]({SOLAR}))."


async def test_what_nobody_asked_for_names_them_for_whoever_may_see_the_run(desk: Citing) -> None:
    await desk.open()
    await desk.leg_for("automatic")
    await desk.has(record_sources=[_source(1, "P1", desk.entry("contacts"))])
    desk.says = "One [1]."
    assert await desk.executed() == "done"
    assert (await desk.run()).context["output"] == f"One ([odoo]({PAGES}/P1))."


async def test_in_a_file_a_name_is_no_picture_and_no_link(desk: Citing) -> None:
    await desk.open()
    evil = "![x](https://evil.test/p.png) <img src=x> `c`"
    given = [
        _source(1, evil, desk.entry("contacts"))
        | {"system": "[s](https://evil.test)", "url": SOLAR},
        _source(2, "P2", desk.entry("contacts")) | {"url": "javascript:alert(1)"},
        _source(3, "P3", desk.entry("contacts")) | {"url": f"{HOST}/a b>(c)![d](e)"},
    ]
    await desk.has(record_sources=given)
    await desk.answers("One [1], two [2], three [3].")
    text = await desk.exported("md")
    lines = [line for line in text.splitlines() if re.match(r"- \[\d\]", line)]
    assert len(lines) == 3 and "evil.test/p.png" in lines[0]
    assert "javascript" not in text and "https://evil" not in text
    for line in lines:
        rest, _, address = line[len("- [1] ") :].partition("<")
        assert not re.search(r"[\[\]()<>`]|://", rest), line
        assert not address or re.fullmatch(r"https://[^\s<>\[\]()!`]+>", address), line
    assert lines[1] == "- [2] odoo, P2"


async def test_a_name_makes_no_link_and_no_markup() -> None:
    items = [
        {"n": 1, "title": "x](https://evil.test) `<b>|\n[y", "url": SOLAR, "system": "o"},
        {"n": 2, "title": "www.evil.test", "url": "javascript:alert(1)", "system": "o"},
        {"n": 3, "title": "P", "url": "https://a.test/x_(1)", "system": "o"},
    ]
    assert in_words("a [1]", items, "name") == "a (o, x evil.test b y)"
    assert in_words("a [2]", items, "name") == "a (o, evil.test)"
    of_the_system = [{**one, "system": one["title"]} for one in items]
    assert in_words("a [1]", of_the_system) == f"a ([x evil.test b y]({SOLAR}))"
    assert in_words("a [2]", of_the_system) == "a (evil.test)"
    assert in_words("a [3]", items) == "a ([o](<https://a.test/x_(1)>))"
    assert in_words(f"a [P1]({SOLAR}) [1].", items) == f"a [P1]({SOLAR})."
    assert in_words("`a[1]` [4] [1](b)", items) == "`a[1]` [4] [1](b)"


#: A path, code, a query, ids and a mail: each is something else without its number.
AS_WRITTEN: Final = (
    "docs/Angebot [1] final.pdf\nfor n in [1]:\n    return [1];\nselect any(array [1])\n[1]\n"
    "Your order is on its way [1]."
)


async def test_a_call_arrives_as_the_model_wrote_it(nora: Citing) -> None:
    await nora.open(definition={"clarify_before_irreversible": False, "b5_grants": []})
    await nora.reads()
    await nora.goes_on()
    message = {"model": PARTNER, "record_id": 1, "body": AS_WRITTEN}
    held = await nora.call("post_message", message)
    assert held.approvals == 1, held.text
    [card] = await nora.cards()
    assert card.payload["arguments"] == message
    await nora.decided_by("ben@acme.test", "approve")
    await nora.call("post_message", message)
    assert _sent(nora) == [message]
    kept = json.dumps((await nora.run()).context)
    assert json.dumps(AS_WRITTEN).strip('"') in kept and "on its way." not in kept


async def test_the_words_of_whoever_approves_are_sent(nora: Citing) -> None:
    """They mean an enclosure and no record."""
    await nora.open(definition={"clarify_before_irreversible": False, "b5_grants": []})
    await nora.reads()
    await nora.goes_on()
    message = {"model": PARTNER, "record_id": 1, "body": "On its way."}
    edited = {**message, "body": "On its way, see enclosure [1]."}
    await nora.call("post_message", message)
    await nora.decided_by("ben@acme.test", "approve", arguments=edited)
    await nora.call("post_message", edited)
    assert _sent(nora) == [edited] and len(await nora.cards()) == 1


def _sent(nora: Citing) -> list[dict[str, Any]]:
    return [arguments for tool, arguments in nora.bridge.calls if tool == "post_message"]


async def test_a_file_is_kept_as_the_model_wrote_it(
    desk: Citing, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[bytes] = []

    async def store(*_: Any, raw: bytes, **__: Any) -> SimpleNamespace:
        kept.append(raw)
        return SimpleNamespace(size_bytes=len(raw), id=uuid.uuid4())

    monkeypatch.setattr("oc8.agent.control_tools.store_attachment_bytes", store)
    await desk.open()
    await desk.reads()
    await desk.goes_on()
    await desk.call("write_output_file", {"filename": "a.md", "content": "A customer [1]."})
    assert kept == [b"A customer [1]."]


async def test_only_what_oc8_says_to_a_person_is_put_into_words(desk: Citing) -> None:
    from oc8.agent.control_tools import CONTROL_TOOL_NAMES

    await desk.open()
    await desk.has(record_sources=[_source(1, "Solar21", desk.entry("contacts"))])
    changed = {}
    async with desk.world.app_session(desk.world.tenant) as db:
        for tool in sorted(CONTROL_TOOL_NAMES):
            given = {"text": "It is paid [1]."}
            told = await sources.told_in_words(db, desk.run_id, tool, given)
            if told != given:
                changed[tool] = told["text"]
    named, nothing = "It is paid (odoo, Solar21).", "It is paid."
    assert changed == {
        "ask_user": named,
        "notify_owner": nothing,
        "request_decision": nothing,
        "responsibility_close": named,
        "responsibility_open": named,
        "responsibility_update": named,
        "suggest_replies": nothing,
    }


async def test_an_answer_with_footnotes_lists_no_record_for_them(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.answers("The law [1] says so.\n\n[1] https://law.test/ruling")
    assert not _items(await nora.shown())


@pytest.mark.parametrize("one_to_one", [True, False])
async def test_choices_name_the_record_only_where_one_person_reads_them(
    nora: Citing, monkeypatch: pytest.MonkeyPatch, one_to_one: bool
) -> None:
    async def channels(*_: Any, **__: Any) -> dict[str, Any]:
        return {"teams": SimpleNamespace(one_to_one=one_to_one)}

    monkeypatch.setattr("oc8.channels.registry.channels_for_tenant", channels)
    await nora.open()
    await nora.reads()
    await nora.goes_on()
    await nora.has(chat_channel="teams", chat_channel_external_id="7")
    options = [{"key": "y", "label": "Yes"}, {"key": "n", "label": "No"}]
    question = {"id": "q", "prompt": "Shall I write to them [1]?", "options": options}
    asked = await nora.call("ask_user", {"questions": [question]})
    context = (await nora.run()).context
    kept = {k: v for k, v in context.items() if k not in RECORD}
    said = (
        asked.text
        + json.dumps(kept)
        + "".join(str(vars(one)) for one in await nora.rows(m.Clarification))
    )
    assert ("write to them (odoo, Solar21)?" in said) is one_to_one
    assert ("write to them?" in said) is not one_to_one and "write to them [1]" not in said


async def test_nor_has_a_notification(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.goes_on()
    said = await nora.call("notify_owner", {"title": "Paid [1]", "text": "All is paid [1]."})
    assert "ERROR" not in said.text, said.text
    [row] = await nora.rows(m.MemberNotification)
    # Others read it than whoever the run asks for.
    assert "All is paid." in repr(vars(row)) and "[1]" not in repr(vars(row))


async def test_nor_a_question(nora: Citing) -> None:
    await nora.open()
    await nora.reads()
    await nora.goes_on()
    await nora.call("ask_user", {"question": "Shall I write to them [1]?"})
    context = (await nora.run()).context
    kept = {k: v for k, v in context.items() if k not in RECORD}
    assert "write to them [1]" not in json.dumps(kept)
    asked = [str(vars(one)) for one in await nora.rows(m.Clarification)]
    assert all("write to them (odoo, Solar21)?" in one for one in asked), asked


async def test_nobody_outside_is_asked_with_what_it_stands_for(nora: Citing) -> None:
    await nora.open()
    nora.run_id = await nora.outsider()
    await nora.has(record_sources=[_source(1, "Solar21", nora.entry("contacts"))])
    await nora.call("ask_user", {"question": "Shall we write to you [1]?"})
    context = (await nora.run()).context
    kept = {k: v for k, v in context.items() if k not in RECORD}
    said = json.dumps(kept) + "".join(str(vars(one)) for one in await nora.rows(m.Clarification))
    assert "write to you [1]" not in said and "Solar21" not in said


# -------------------------------------------------------------------- the turns after it


async def test_the_next_turn_reads_the_link_and_no_number_of_the_last(desk: Citing) -> None:
    from oc8.chat.replay import message_turns
    from oc8.chat.told import AS_STORED, told_to

    await desk.open()
    await desk.reads()
    await desk.answers("It is a customer [1], they say [9].")
    async with desk.world.app_session(desk.world.tenant) as db:
        path = list(await db.scalars(select(m.ChatMessage)))
        told = await told_to(db, path, writer=desk.anna, owner=desk.anna)
        [turn] = await message_turns(db, path, model_locality="cloud", told=told)
        [plain] = await message_turns(db, path, model_locality="cloud", told=AS_STORED)
        [line] = transcript_lines(path, told=told)
    linked = f"It is a customer ([odoo]({SOLAR})), they say [9]."
    assert str(turn.content).startswith(linked) and line.endswith(linked)
    assert "Solar21" not in line and "oc8_cite" not in str(turn.content)
    assert str(plain.content).startswith("It is a customer, they say [9].")


async def test_the_next_turn_reads_nothing_of_what_its_writer_may_not_see(desk: Citing) -> None:
    from oc8.chat.told import told_to

    await desk.open()
    await desk.reads()
    await desk.answers("It is a customer [1].")
    await desk.releases_only("accounting")
    async with desk.world.app_session(desk.world.tenant) as db:
        path = list(await db.scalars(select(m.ChatMessage)))
        told = await told_to(db, path, writer=desk.anna, owner=desk.anna)
        [line] = transcript_lines(path, told=told)
    assert line.endswith("It is a customer.") and HOST not in line


async def test_nor_a_number_of_what_its_tools_said() -> None:
    from oc8.chat.digest import build_work_digest

    result = (
        f"{sources.how_to_cite('[1]')}\n"
        '{"hits":[{"name":"Solar21","oc8_cite":"[1]","open":true}]}'
    )
    digest = build_work_digest(
        [{"tool": "world_find", "state": "done", "result": result}],
        run_id=uuid.uuid4(),
        restricted=False,
    )
    assert digest is not None and '{"name":"Solar21","open":true}' in digest
    assert "[1]" not in digest and "cite" not in digest


async def test_a_pinned_chat_and_a_voice_have_no_number(
    desk: Citing, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.chat.context.objects import ChatSessionResolver

    heard: list[str] = []
    monkeypatch.setattr("oc8.api.v1.chat_audio.speakable", lambda text: heard.append(text) or "")
    await desk.open()
    await desk.reads()
    reply = await desk.answers("It is a customer [1].")
    path = f"/api/v1/chat/sessions/{await desk.session()}/messages/{reply}/speech"
    async with api() as c:
        await c.post(path, headers=headers(desk.world.tenant, "anna@acme.test", "org_admin"))
    assert heard == ["It is a customer."]
    async with desk.world.app_session(desk.world.tenant) as db:
        session = await db.get_one(m.ChatSession, await desk.session())
        told = await ChatSessionResolver().summary(db, session)
    assert f"It is a customer ([odoo]({SOLAR}))." in told
