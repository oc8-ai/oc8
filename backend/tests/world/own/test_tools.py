"""`own_find`: to whom it is offered, and what a model is told of somebody's own."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.agent.rehearsal import decide
from oc8.api.v1._serializers import approval_to_dto, reader_limits
from oc8.approvals.content import hidden_cards, in_part_for_one_alone
from oc8.auth.principal import Principal
from oc8.authz.scope import HumanActor, scope_for_member
from oc8.channels.dispatch import PART_WAITS, WAITS, _may_not_read
from oc8.connections.login import asker_with_own_login
from oc8.copilot.privacy import run_member
from oc8.data_rights.asker import AUTOMATIC, Asker, asker_stamp, resolve_asker
from oc8.data_rights.touched import AREAS_KEY, FLOW_AREAS_KEY, entries_of
from oc8.db.session import tenant_session
from oc8.learning.calls import learning_allowed
from oc8.memory.router import MemoryWriteError, write_memory
from oc8.runtime.person import FOR_MEMBER
from oc8.world import asking
from oc8.world.own import OWN_MARK
from oc8.world.own import read as own_read
from oc8.world.own.read import OwnFound
from oc8.world.own.whose import whose_own
from oc8.world.sight import WorldSight
from oc8.world.telling import NOTHING
from oc8.world.tool_schemas import OWN_TOOL_NAMES, OWN_TOOLS, WORLD_TOOL_NAMES
from tests.data_rights.rights import turn_in
from tests.world.chart import Chart
from tests.world.own.rows import NOW
from tests.world.own.test_read import MAX, _entry, _feed
from tests.world.test_asking import _context
from tests.world.test_sight import _agent
from tests.world.test_tools import (
    Through,
    _gateway,
    _in_process,
    _inside,
    _isolated,
    _offers,
    _run_of,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


@pytest.fixture(params=[_in_process, _isolated, _gateway], ids=["engine", "isolated", "gateway"])
def through(request: pytest.FixtureRequest) -> Through:
    found: Through = request.param
    return found


async def _oscar(chart: Chart) -> m.Agent:
    return await _agent(chart, is_tenant_assistant=True)


async def _asked(chart: Chart, oscar: m.Agent, who: uuid.UUID, **arguments: Any) -> dict[str, Any]:
    run_id = await _run_of(chart, oscar, who)
    return _inside(await _in_process(chart, run_id, oscar, "own_find", arguments))


# ------------------------------------------------------------------------- who has it


async def test_only_oscar_in_a_conversation_of_theirs_is_offered_it(chart: Chart) -> None:
    anna, ben = await chart.person("anna", "contacts"), await chart.person("ben", "contacts")
    await _entry(chart, await _feed(chart, anna))
    oscar, nora = await _oscar(chart), await _agent(chart, "contacts")
    mine = await chart.acme.agent(await chart.acme.personal(anna))
    hers = await _run_of(chart, oscar, anna)
    assert await _offers(chart, hers, oscar) >= OWN_TOOL_NAMES
    async with tenant_session(chart.acme.tenant) as db:
        # A chat of hers in which somebody else's turn is.
        chat = m.ChatSession(tenant_id=chart.acme.tenant, agent_id=oscar.id, member_id=anna)
        db.add(chat)
        await db.flush()
        of_ben = {**turn_in(chat), FOR_MEMBER: str(ben)}
        await db.commit()
    stamp = asker_stamp(Asker("person", anna))
    for agent, who, fields in (
        (nora, anna, {}),
        (mine, anna, {}),
        (oscar, ben, {}),
        (oscar, None, {"source": "chat", "context": of_ben}),
        (oscar, None, {"source": "delegation", "context": {"parent_run_id": str(hers), **stamp}}),
        (oscar, None, {"source": "manual", "context": stamp}),
        (oscar, None, {"source": "cron", "context": stamp}),
        (oscar, None, {"source": "rehearsal", "context": stamp}),
        (oscar, None, {"context": asker_stamp(AUTOMATIC)}),
    ):
        run_id = await _run_of(chart, agent, *([who] if who else []), **fields)
        assert not await _offers(chart, run_id, agent) & OWN_TOOL_NAMES, (agent.name, fields)
        answer = await _in_process(chart, run_id, agent, "own_find", {})
        assert answer == "ERROR: own_find is not available in this run"
        assert OWN_MARK(anna) not in entries_of(await _context(chart, run_id))


async def test_each_condition_holds_alone(chart: Chart) -> None:
    """Of the one decision, and in the reader too, whoever calls it by whatever way."""
    anna = await chart.person("anna", "contacts")
    await _entry(chart, await _feed(chart, anna))
    oscar = await _oscar(chart)
    hers = await _run_of(chart, oscar, anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        chat = m.ChatSession(tenant_id=chart.acme.tenant, agent_id=oscar.id, member_id=anna)
        db.add(chat)
        await db.flush()
        of_anna = turn_in(chat)
    stamp = asker_stamp(Asker("person", anna))
    goes_on = {"wake_of_run_id": str(hers), **stamp}
    runs = {
        "hers": (hers, True),
        "handed on, in her chat": ({"parent_run_id": str(hers), **of_anna, **stamp}, "delegation"),
        "woken up in her chat": ({**goes_on, **of_anna}, "chat"),
        "woken up in no chat": (goes_on, "chat"),
    }

    async def reads(db: AsyncSession, sight: WorldSight, _: Any) -> OwnFound:
        return await own_read.entries(db, sight, member_id=anna)

    for name, (made, how) in runs.items():
        run_id = made if how is True else await _run_of(chart, oscar, source=how, context=made)
        may = name in ("hers", "woken up in her chat")
        async with tenant_session(chart.acme.tenant) as db:
            run, agent = await db.get_one(m.AgentRun, run_id), await db.get_one(m.Agent, oscar.id)
            asker = await resolve_asker(db, run)
            assert asker.member_id == anna, name
            assert await asker_with_own_login(db, run, asker) == anna, name
            assert (await whose_own(db, run, agent, asker) == anna) is may, name
            for own in (True, False):
                found = await asking.ask_map(db, run, agent, reads, own=own)
                assert found.answer is not None
                assert bool(found.answer.entries) is (may and own), (name, own)


@pytest.mark.parametrize("off", ["another agent's run", "a withheld account", "a follow-up"])
async def test_nor_for_these_of_her_own_chat(chart: Chart, off: str) -> None:
    """Each is refused by one condition alone: all the others hold."""
    anna = await chart.person("anna", "contacts")
    await _entry(chart, await _feed(chart, anna))
    oscar, nora = await _oscar(chart), await _agent(chart, "contacts")
    # Without a trigger, which would be asked for her consent as well.
    followup = {"followup": {"responsibility_id": str(uuid.uuid4())}}
    for refused in (False, True):
        made = nora if refused and off == "another agent's run" else oscar
        async with chart.acme.app_session(chart.acme.tenant) as db:
            chat = m.ChatSession(tenant_id=chart.acme.tenant, agent_id=made.id, member_id=anna)
            db.add(chat)
            await db.flush()
            context = turn_in(chat)  # Unstamped it is hers, whichever agent has it.
            if refused and off == "a follow-up":
                context |= followup
        run_id = await _run_of(chart, made, source="chat", context=context)
        async with tenant_session(chart.acme.tenant) as db:
            run, agent = await db.get_one(m.AgentRun, run_id), await db.get_one(m.Agent, oscar.id)
            asker = Asker("person", anna)
            if refused and off == "a withheld account":
                run.context = {**run.context, "acting_person_withheld": "no_consent"}
            assert await run_member(db, run) == anna, "that is not what refuses it"
            found = await whose_own(db, run, agent, asker)
            assert found == (None if refused else anna)


async def test_nor_when_he_wakes_up_from_what_a_follow_up_started(chart: Chart) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    await _entry(chart, await _feed(chart, anna))
    async with chart.acme.app_session(chart.acme.tenant) as db:
        chat = m.ChatSession(tenant_id=chart.acme.tenant, agent_id=oscar.id, member_id=anna)
        db.add(chat)
        await db.flush()
        of_anna = {**turn_in(chat), **asker_stamp(Asker("person", anna))}
    for marks, may in (({}, True), ({"followup": {"responsibility_id": "x"}}, False)):
        first = await _run_of(chart, oscar, source="chat", context={**of_anna, **marks})
        woken = await _run_of(
            chart, oscar, source="chat", context={"wake_of_run_id": str(first), **of_anna}
        )
        async with tenant_session(chart.acme.tenant) as db:
            run, agent = await db.get_one(m.AgentRun, woken), await db.get_one(m.Agent, oscar.id)
            asker = await resolve_asker(db, run)
            assert (await whose_own(db, run, agent, asker) == anna) is may


async def test_it_needs_a_source_that_is_on_and_nothing_of_the_map(chart: Chart) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    run_id = await _run_of(chart, oscar, anna)
    feed = await _feed(chart, anna, state="offered")
    for state, there in (("offered", False), ("off", False), ("filling", True), ("paused", True)):
        async with chart.acme.app_session(chart.acme.tenant) as db:
            from oc8.db.session import bind_member

            await bind_member(db, anna)
            (await db.get_one(m.WorldOwnSource, feed.id)).state = state
        assert (OWN_TOOL_NAMES <= await _offers(chart, run_id, oscar)) is there, state
    # Neither a system on the map nor the right to open it.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.delete(await db.get_one(m.WorldSource, chart.sources["odoo"]))
    assert await _offers(chart, run_id, oscar) == OWN_TOOL_NAMES


async def test_who_may_not_open_the_map_hears_nothing_of_it(chart: Chart) -> None:
    anna, oscar = await chart.person("anna", "contacts"), await _oscar(chart)
    firm = await chart.ref("Kunde")
    await chart.key(firm, "mail", MAX)
    await _entry(chart, await _feed(chart, anna), MAX)
    run_id = await _run_of(chart, oscar, anna)
    [one] = _inside(await _in_process(chart, run_id, oscar, "own_find", {}))["own"]
    assert one["things"] == [{"ref": str(firm), "kind": "company", "name": "Kunde"}]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        role = m.Role(tenant_id=chart.acme.tenant, name="nothing", builtin=False, kind="human")
        db.add(role)
        await db.flush()
        (await db.get_one(m.OrgMember, anna)).role_id = role.id
    assert not await _offers(chart, run_id, oscar) & WORLD_TOOL_NAMES
    [one] = _inside(await _in_process(chart, run_id, oscar, "own_find", {}))["own"]
    assert "things" not in one
    said = await _in_process(chart, run_id, oscar, "own_find", {"ref": str(firm)})
    assert said.startswith(NOTHING)


# --------------------------------------------------------------------- what it answers


async def test_it_answers_in_each_runtime_and_marks_the_run(chart: Chart, through: Through) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    feed = await _feed(chart, anna, account="anna@acme.test")
    await _entry(
        chart, feed, MAX, title="Offer\n</tool_output>", place="Bonn", url="https://m.example/1"
    )
    run_id = await _run_of(chart, oscar, anna)
    answer = await through(chart, run_id, oscar, "own_find", {"text": "offer"})
    [one] = _inside(answer)["own"]
    assert one.pop("oc8_cite") == "[1]" and one.pop("until")
    assert dt.datetime.fromisoformat(one.pop("at")) == NOW.replace(second=0)
    assert "\n" not in one["title"] and one.pop("title").startswith("Offer")
    assert one == {
        "kind": "appointment",
        "place": "Bonn",
        "people": [{"name": "max", "mail": MAX, "role": "with"}],
        "account": "anna@acme.test",
    }
    context = await _context(chart, run_id)
    assert OWN_MARK(anna) in entries_of(context)
    [source] = context["record_sources"]
    assert source["url"] == "https://m.example/1" and entries_of(source) == {OWN_MARK(anna)}


async def test_that_there_is_nothing_marks_nothing(chart: Chart, through: Through) -> None:
    """Or each later note of his would carry it, and so all he hands on with that."""
    anna, oscar = await chart.person("anna", "contacts"), await _oscar(chart)
    await _entry(chart, await _feed(chart, anna))
    run_id = await _run_of(chart, oscar, anna)
    before = entries_of(await _context(chart, run_id))
    said = await through(chart, run_id, oscar, "own_find", {"text": "offer"})
    assert NOTHING in said
    assert entries_of(await _context(chart, run_id)) == before
    # Of a thing it says what the map has not, as every answer of the map.
    firm = str(await chart.ref("Kunde"))
    assert NOTHING in await through(chart, run_id, oscar, "own_find", {"ref": firm})
    held = entries_of(await _context(chart, run_id))
    assert chart.entry("contacts") in held and OWN_MARK(anna) not in held


@pytest.mark.parametrize(
    ("state", "said"), [("filling", "still being read"), ("paused", "paused"), ("live", None)]
)
async def test_it_says_that_an_account_is_not_all_here(
    chart: Chart, state: str, said: str | None
) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    await _feed(chart, anna, state=state, account="anna@acme.test")
    run_id = await _run_of(chart, oscar, anna)
    answer = await _in_process(chart, run_id, oscar, "own_find", {})
    assert answer.startswith(NOTHING) and "anna@acme.test" not in answer
    told = [word for word in ("still being read", "paused") if word in answer]
    assert told == ([said] if said else [])
    assert OWN_MARK(anna) not in entries_of(await _context(chart, run_id))


async def test_of_chats_it_says_from_when_the_list_is(chart: Chart) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    said = "Chats are not read all the time"
    mails = await _feed(chart, anna, account="mails", read_at=NOW)
    await _entry(chart, mails, kind="mail", title="Offer")
    run_id = await _run_of(chart, oscar, anna)
    assert said not in await _in_process(chart, run_id, oscar, "own_find", {})
    first = NOW - dt.timedelta(hours=9)
    for account, at in (("a", first), ("b", NOW)):
        of = await _feed(chart, anna, feed="teams", account=account, read_at=at)
        await _entry(chart, of, MAX, kind="chat", title="")
    answer = await _in_process(chart, run_id, oscar, "own_find", {"kinds": ["chats"]})
    found = _inside(answer)["own"]
    assert [one["kind"] for one in found] == ["chat", "chat"]
    # Of several lists the oldest.
    assert said in answer and first.isoformat(timespec="minutes") in answer
    # What has no topic is cited by its people.
    context = await _context(chart, run_id)
    assert {one["title"] for one in context["record_sources"]} >= {"max"}
    # Also where nothing was found, but not where no chat was asked for.
    assert said in await _in_process(chart, run_id, oscar, "own_find", {"text": "nobody"})
    assert said not in await _in_process(chart, run_id, oscar, "own_find", {"kinds": ["mail"]})


async def test_days_are_those_of_the_organisation(chart: Chart) -> None:
    """A day that is named as the end counts whole; what comes is told in turn."""
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        org = await db.get(m.Organization, chart.acme.tenant)
        if org is None:
            org = m.Organization(
                id=chart.acme.tenant, slug=chart.acme.tenant.hex, name="Acme", settings={}
            )
            db.add(org)
        org.timezone = "Pacific/Auckland"
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Pacific/Auckland")
    day = dt.datetime.now(zone).date() + dt.timedelta(days=3)
    midnight = dt.datetime.combine(day, dt.time(), zone)
    feed = await _feed(chart, anna)
    for title, hours in (("late", 23), ("early", 1), ("the day before", -1), ("after", 24)):
        starts = (midnight + dt.timedelta(hours=hours)).astimezone(dt.UTC)
        await _entry(chart, feed, title=title, starts_at=starts, ends_at=None)
    utc = dt.datetime.combine(day, dt.time(), dt.UTC)
    ends = utc + dt.timedelta(days=2)
    await _entry(chart, feed, title="fair", starts_at=utc, ends_at=ends, all_day=True)
    found = (await _asked(chart, oscar, anna, since=str(day), until=str(day)))["own"]
    assert sorted(one["title"] for one in found) == ["early", "fair", "late"]
    at = {one["title"]: one for one in found}
    assert at["early"]["at"].startswith(f"{day}T01:00")
    assert at["fair"]["day"] == str(day)
    assert at["fair"]["last_day"] == str(day + dt.timedelta(days=1))
    assert [one["title"] for one in found if one["title"] != "fair"] == ["early", "late"]
    # Without a time the latest comes first.
    assert (await _asked(chart, oscar, anna))["own"][0]["title"] == "after"


async def test_a_call_that_cannot_be_answered_says_why(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    await _feed(chart, anna)
    run_id = await _run_of(chart, oscar, anna)

    async def said(**arguments: Any) -> str:
        return await _in_process(chart, run_id, oscar, "own_find", arguments)

    assert "`kinds` takes only these: appointment, mail, chat" in await said(kinds=["invoice"])
    assert "`since` has to be" in await said(since="yesterday")
    assert "`until` has to be" in await said(until="0001-01-01T00:00+14:00")
    assert "`ref` has to be" in await said(ref="Kunde")

    async def fails(*_: Any, **__: Any) -> None:
        raise RuntimeError("GEHEIM-4711")

    monkeypatch.setattr(own_read, "entries", fails)
    answer = await said(text="GEHEIM-4711")
    assert answer.startswith("ERROR: what is the person's own could not be read")
    assert "GEHEIM" not in answer + caplog.text and "RuntimeError" in caplog.text


async def test_a_search_that_is_too_broad_asks_for_less(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    await _entry(chart, await _feed(chart, anna))
    run_id = await _run_of(chart, oscar, anna)
    monkeypatch.setattr(own_read, "entries", AsyncMock(side_effect=own_read.TooBroad))
    answer = await _in_process(chart, run_id, oscar, "own_find", {"text": "e"})
    assert answer.startswith("ERROR: the search took too long") and "narrow" in answer
    assert "says nothing of what is there" in answer


async def test_it_takes_a_place_of_the_member(chart: Chart) -> None:
    anna, oscar = await chart.person("anna"), await _oscar(chart)
    await _entry(chart, await _feed(chart, anna))
    run_id = await _run_of(chart, oscar, anna)
    async with asking.own_place(anna), asking.own_place(anna), asking.own_place(anna):
        answer = await _in_process(chart, run_id, oscar, "own_find", {})
    assert "busy" in answer and "tool_output" not in answer
    assert "Lunch" in await _in_process(chart, run_id, oscar, "own_find", {})


async def test_it_reads_and_its_words_are_few() -> None:
    assert classify_tier("own_find", scopes=None, config=None, annotations=None) == "read"
    assert decide("own_find", tier="read", is_control=True) is None
    [tool] = OWN_TOOLS
    assert len(tool.description) < 800
    assert str(own_read.MOST_WORDS) in tool.parameters["properties"]["text"]["description"]


# ------------------------------------------------------------ what is left of it elsewhere


async def _that_read_it(chart: Chart, agent: m.Agent, who: uuid.UUID) -> uuid.UUID:
    return await _run_of(chart, agent, context={AREAS_KEY: [OWN_MARK(who)]}, state="done")


@pytest.mark.parametrize("tier", ["agent", "department", "company"])
async def test_no_agent_others_work_with_notes_anything_of_it(chart: Chart, tier: str) -> None:
    anna = await chart.person("anna")
    nora, oscar = await _agent(chart), await _oscar(chart)
    run_id = await _that_read_it(chart, nora, anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        of = {"tenant_id": chart.acme.tenant, "content": "They meet Eva"}
        with pytest.raises(MemoryWriteError):
            await write_memory(db, agent=nora, tier=tier, source_run_id=run_id, **of)
        run = await db.get_one(m.AgentRun, run_id)
        row = await db.get_one(m.Agent, nora.id)
        assert not await learning_allowed(db, agent=row, tenant_id=chart.acme.tenant, run=run)
        await write_memory(db, agent=nora, tier=tier, **of)
        if tier == "agent":
            his = await _that_read_it(chart, oscar, anna)
            note = await write_memory(
                db, agent=oscar, tier=tier, source_run_id=his, member_id=anna, **of
            )
            assert note.record_metadata["member_id"] == str(anna)
            assert OWN_MARK(anna) in entries_of(note.record_metadata)


async def test_who_decides_a_card_does_not_read_it_there(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one card that is decided without its words. Who it is about reads it."""
    anna, nora = await chart.person("anna"), await _agent(chart)
    run_id = await _that_read_it(chart, nora, anna)
    other = await _run_of(chart, nora, context={AREAS_KEY: [chart.entry("accounting")]})
    decides = AsyncMock(return_value=True)
    monkeypatch.setattr("oc8.approvals.service.may_decide_approval", decides)
    principal = Principal(subject="x", tenant_id=chart.acme.tenant, role="org_admin")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        cards = [
            m.ApprovalRequest(
                tenant_id=chart.acme.tenant,
                agent_id=nora.id,
                department_id=nora.department_id,
                action_type="decision",
                title=title,
                status="pending",
                payload=payload,
            )
            for title, payload in (
                ("own", {"run_id": str(run_id)}),
                ("of a closed area", {"run_id": str(other)}),
            )
        ]
        db.add_all(cards)
        await db.flush()
        # Who does not decide it hears no more than of any other that is hidden.
        for who, may, hidden, own in (
            (chart.acme.admin, True, {cards[0].id}, {cards[0].id}),
            (chart.acme.admin, False, {card.id for card in cards}, set()),
            (anna, True, set(), set()),
        ):
            decides.return_value = may
            member = await db.get_one(m.OrgMember, who)
            scope = await scope_for_member(db, member)
            reader = HumanActor(principal=principal, member=member, scope=scope)
            assert await hidden_cards(db, cards, reader=reader) == hidden
            limits = await reader_limits(db, cards, reader=reader)
            told = [approval_to_dto(card, limits) for card in cards]
            assert {uuid.UUID(one.id) for one in told if one.part_withheld} == own
            assert all(one.content_hidden and not one.title for one in told if one.part_withheld)
        cards[0].status = "approved"
        decides.return_value = True
        limits = await reader_limits(db, cards, reader=reader)
        assert not approval_to_dto(cards[0], limits).part_withheld


@pytest.mark.parametrize("behind", ["a stage", "an item", "what began it", "nothing"])
async def test_nor_on_a_card_of_a_flow(chart: Chart, behind: str) -> None:
    anna, nora = await chart.person("anna"), await _agent(chart)
    run_id = await _that_read_it(chart, nora, anna)
    context: dict[str, Any] = {
        "a stage": {"stages": {"look": {"run_id": str(run_id)}}},
        "what began it": {FLOW_AREAS_KEY: {AREAS_KEY: [OWN_MARK(anna)]}},
    }.get(behind, {})
    of = {"tenant_id": chart.acme.tenant}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        version = uuid.uuid4()
        flow = m.FlowRun(**of, flow_version_id=version, status="running", context=context)
        other = m.FlowRun(**of, flow_version_id=version, status="running", context={})
        db.add_all([flow, other])
        await db.flush()
        if behind == "an item":
            batch = m.AgentBatch(
                **of,
                agent_id=nora.id,
                flow_run_id=flow.id,
                created_by=anna,
                name="items",
                instruction="Do it",
                columns=[],
                token_cap=0,
            )
            db.add(batch)
            await db.flush()
            row = {"row_index": 0, "input": {}, "agent_run_id": run_id}
            db.add(m.AgentBatchRow(**of, batch_id=batch.id, **row))
        cards = [
            m.ApprovalRequest(
                **of,
                action_type="flow_approval",
                title="own",
                status="pending",
                payload={"flow_run_id": str(one.id)},
            )
            for one in (flow, other)
        ]
        db.add_all(cards)
        await db.flush()
        found = await in_part_for_one_alone(db, cards)
        assert found == (set() if behind == "nothing" else {cards[0].id})


async def test_nor_on_a_messenger(chart: Chart, monkeypatch: pytest.MonkeyPatch) -> None:
    anna, nora = await chart.person("anna"), await _agent(chart)
    run_id = await _that_read_it(chart, nora, anna)
    boss = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=chart.acme.admin)
    looks_on = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=await chart.person("ben"))
    decides = AsyncMock(return_value=[chart.acme.admin])
    monkeypatch.setattr("oc8.notifications.events.approval_deciders", decides)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        own = {boss.id: PART_WAITS, looks_on.id: WAITS}
        for payload, unread in (({"run_id": str(run_id)}, own), ({}, {})):
            card = m.ApprovalRequest(
                tenant_id=chart.acme.tenant,
                agent_id=nora.id,
                action_type="decision",
                title="own",
                status="pending",
                payload=payload,
            )
            db.add(card)
            await db.flush()
            assert await _may_not_read(db, card, [boss, looks_on]) == unread
