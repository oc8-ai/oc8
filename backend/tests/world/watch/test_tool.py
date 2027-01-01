"""`world_watch`: Oscar shows a member what they watch and prepares a card. Only the member
starts or ends a watch, with the button on it and so by the page's own way."""

from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import ControlOutcome, execute_control_tool
from oc8.agent.harness.stages.b_risk_tier import classify_tier
from oc8.agent.rehearsal import decide
from oc8.authz.pdp import Decision, Effect
from oc8.data_rights.asker import AUTOMATIC, Asker, asker_stamp
from oc8.data_rights.touched import entries_of
from oc8.modelrouter import ToolCall
from oc8.runtime.person import FOR_MEMBER
from oc8.world.own import OWN_MARK
from oc8.world.telling import NOTHING
from oc8.world.tool_schemas import MAP_TOOLS, WORLD_TOOL_NAMES
from oc8.world.watch import store
from tests.data_rights.rights import turn_in
from tests.world.chart import Chart
from tests.world.test_asking import _context
from tests.world.test_page_api import ANNA
from tests.world.test_shared_notes import _loses_the_right
from tests.world.test_sight import _agent
from tests.world.test_tools import (
    Through,
    _engine,
    _gateway,
    _inside,
    _isolated,
    _offers,
    _run_of,
)
from tests.world.watch.fleet import fleet
from tests.world.watch.test_store import MOVED, NEW, _made, _make, _mine, _rows

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

WATCH = "world_watch"
CARD = "watch_card"
NOT_HERE = f"ERROR: {WATCH} is not available in this run"
ON_TICKETS = {"do": "create", "list_kind": "ticket", "events": [NEW]}


async def _oscar(chart: Chart) -> m.Agent:
    """There is one."""
    async with chart.acme.app_session(chart.acme.tenant) as db:
        there = await db.scalar(select(m.Agent).where(m.Agent.is_tenant_assistant))
    return there or await _agent(chart, is_tenant_assistant=True)


async def _calls(
    chart: Chart, run_id: uuid.UUID, agent: m.Agent, **arguments: Any
) -> ControlOutcome:
    async with _engine(chart, run_id) as (db, run):
        outcome = await execute_control_tool(
            db,
            tenant_id=chart.acme.tenant,
            agent=await db.get_one(m.Agent, agent.id),
            task=await db.get_one(m.Task, run.task_id),
            tc=ToolCall(id="c", name=WATCH, arguments=arguments),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
        )
        assert outcome is not None
        await db.commit()
        return outcome


async def _asked(chart: Chart, who: uuid.UUID, **arguments: Any) -> ControlOutcome:
    oscar = await _oscar(chart)
    return await _calls(chart, await _run_of(chart, oscar, who), oscar, **arguments)


# ------------------------------------------------------------------------- who has it


async def test_only_oscar_in_a_live_conversation_of_theirs_has_it(chart: Chart) -> None:
    anna, ben = await chart.person("anna", "support"), await chart.person("ben", "support")
    oscar, nora = await _oscar(chart), await _agent(chart, "support")
    mine = await chart.acme.agent(await chart.acme.personal(anna))
    hers = await _run_of(chart, oscar, anna)
    assert WATCH in await _offers(chart, hers, oscar)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        chat = m.ChatSession(tenant_id=chart.acme.tenant, agent_id=oscar.id, member_id=anna)
        db.add(chat)
        await db.flush()
        of_ben = {**turn_in(chat), FOR_MEMBER: str(ben)}
        follow_up = {**turn_in(chat), "followup": {"trigger_id": str(uuid.uuid4())}}
    stamp = asker_stamp(Asker("person", anna))
    for agent, who, fields in (
        (nora, anna, {}),
        (mine, anna, {}),
        (oscar, None, {"source": "chat", "context": of_ben}),
        (oscar, None, {"source": "chat", "context": follow_up}),
        (oscar, None, {"source": "delegation", "context": {"parent_run_id": str(hers), **stamp}}),
        (nora, None, {"source": "delegation", "context": {"parent_run_id": str(hers), **stamp}}),
        (oscar, None, {"source": "manual", "context": stamp}),
        (oscar, None, {"source": "cron", "context": stamp}),
        (oscar, None, {"source": "flow", "context": stamp}),
        (oscar, None, {"source": "rehearsal", "context": stamp}),
        (oscar, None, {"context": asker_stamp(AUTOMATIC)}),
    ):
        run_id = await _run_of(chart, agent, *([who] if who else []), **fields)
        assert WATCH not in await _offers(chart, run_id, agent), (agent.name, fields)
        for call in ({"do": "list"}, ON_TICKETS):
            said = await _calls(chart, run_id, agent, **call)
            assert (said.output, said.rendered_component) == (NOT_HERE, None), (agent.name, fields)


async def test_who_may_not_open_the_overview_has_it_not(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    oscar = await _oscar(chart)
    await _loses_the_right(chart, anna)
    run_id = await _run_of(chart, oscar, anna)
    assert WATCH not in await _offers(chart, run_id, oscar)
    assert (await _calls(chart, run_id, oscar, do="list")).output == NOT_HERE


async def test_a_colleagues_oscar_tells_nothing_of_hers(chart: Chart) -> None:
    await chart.person("anna", "support")
    ben = await chart.person("ben", "support")
    made = await _made(chart, listKind="ticket", name="MARK77")
    said = await _asked(chart, ben, do="list")
    assert "MARK77" not in said.output and made["id"] not in said.output
    gone, hers = [
        await _asked(chart, ben, do="end", watch=one) for one in (str(uuid.uuid4()), made["id"])
    ]
    assert hers == gone
    assert NOTHING in hers.output and hers.rendered_component is None
    assert await _mine(chart) == [made]


async def test_a_rehearsal_starts_and_ends_nothing() -> None:
    tier = classify_tier(WATCH, scopes=None, config=None, annotations=None)
    assert tier == "read"
    assert decide(WATCH, tier=tier, is_control=True) is not None


# --------------------------------------------------------------------- only with their yes


async def test_nothing_is_watched_or_ended_without_their_yes(
    chart: Chart, caplog: pytest.LogCaptureFixture
) -> None:
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts", "support")
    call = {"do": "create", "ref": str(firm), "events": [NEW]}
    with caplog.at_level(logging.DEBUG, logger="oc8"):
        said = await _asked(chart, anna, **call, link={"kind": "ticket", "open": True})
    assert await _rows(chart, anna) == []
    assert "Nothing is watched yet" in said.output and _inside(said.output)["on"]["name"]
    assert "Solar21" not in caplog.text and str(firm) not in caplog.text
    assert said.suspend is None
    assert said.rendered_component == {
        "component_key": CARD,
        "props": {
            "do": "create",
            "refId": str(firm),
            "events": [NEW],
            "link": {"kind": "ticket", "open": True},
        },
    }
    # Their yes: what the card holds is what the page's own way takes.
    body = {key: value for key, value in said.rendered_component["props"].items() if key != "do"}
    made = await _made(chart, **body)
    assert (made["ownLogin"], made["agent"], made["name"]) == (False, None, None)

    said = await _asked(chart, anna, do="end", watch=made["id"])
    assert "Nothing has ended yet" in said.output
    card = {"component_key": CARD, "props": {"do": "end", "watchId": made["id"]}}
    assert said.rendered_component == card
    assert [one["id"] for one in await _mine(chart)] == [made["id"]]


async def test_the_card_holds_choices_and_no_words(chart: Chart) -> None:
    """Whatever Oscar was told: neither a name nor a task, a login or an agent."""
    anna = await chart.person("anna", "support")
    more = {"name": "MARK77", "task": "MARK77", "own_login": True, "agent_id": str(uuid.uuid4())}
    said = await _asked(chart, anna, **ON_TICKETS, open_only=True, **more)
    assert said.rendered_component is not None
    props = {"do": "create", "listKind": "ticket", "openOnly": True, "events": [NEW], "link": None}
    assert said.rendered_component["props"] == props
    assert "MARK77" not in said.output
    bad = [{"kind": "MARK77", "what": "created"}, {"kind": "ticket", "what": "MARK77"}, "MARK77"]
    for event in bad:
        said = await _asked(chart, anna, do="create", list_kind="ticket", events=[event])
        assert "MARK77" not in said.output and said.rendered_component is None


async def test_the_card_comes_in_every_runtime(chart: Chart) -> None:
    anna, oscar = await chart.person("anna", "support"), await _oscar(chart)
    runtimes: list[Through] = [_isolated, _gateway]
    for through in runtimes:
        run_id = await _run_of(chart, oscar, anna)
        assert "Nothing is watched yet" in await through(chart, run_id, oscar, WATCH, ON_TICKETS)
        [card] = (await _context(chart, run_id))["rendered_components"]
        assert card["component_key"] == CARD


async def test_two_cards_at_the_same_moment_are_both_kept(chart: Chart) -> None:
    """A command line runtime may call twice at once."""
    anna, oscar = await chart.person("anna", "support"), await _oscar(chart)
    run_id = await _run_of(chart, oscar, anna)
    moved = {**ON_TICKETS, "events": [MOVED]}
    for _ in range(3):
        await asyncio.gather(
            *(_gateway(chart, run_id, oscar, WATCH, call) for call in (ON_TICKETS, moved))
        )
    cards = (await _context(chart, run_id))["rendered_components"]
    kept = sorted(card["props"]["events"][0]["what"] for card in cards)
    assert kept == ["created"] * 3 + ["status_changed"] * 3


async def test_where_there_is_no_card_it_only_lists(chart: Chart) -> None:
    """A messenger shows no button."""
    anna, oscar = await chart.person("anna", "support"), await _oscar(chart)
    made = await _made(chart, listKind="ticket")
    run_id = await _run_of(chart, oscar, anna)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        run.context = {**run.context, "door": "messenger"}
    for call in (ON_TICKETS, {"do": "end", "watch": made["id"]}):
        said = await _calls(chart, run_id, oscar, **call)
        assert said.output.startswith("ERROR: ") and "My watches" in said.output
        assert said.rendered_component is None


# -------------------------------------------------------------- the same as on the page


async def test_a_hidden_entry_is_answered_as_one_that_is_not_there(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna", "contacts", "support")
    for do in ("choices", "create"):
        hidden, gone = [
            await _asked(chart, anna, do=do, ref=str(ref), events=[NEW])
            for ref in (order, uuid.uuid4())
        ]
        assert hidden == gone and hidden.rendered_component is None
        assert NOTHING in hidden.output
        lists = [
            await _asked(
                chart, anna, do=do, list_kind=kind, events=[{"kind": kind, "what": "created"}]
            )
            for kind in ("order", "never_heard_of")
        ]
        assert lists[0] == lists[1] and lists[0].rendered_component is None


async def test_only_what_is_offered_there(
    chart: Chart, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vans = await fleet(chart, tmp_path, monkeypatch)
    van = await vans.ref("V1", "van", system="fleet")
    team = await vans.acme.team("Vans")
    await vans.acme.release(team, "fleet", ("contacts", "projects"))
    anna = await vans.acme.person(ANNA, team)
    seen = _inside((await _asked(vans, anna, do="choices", ref=str(van))).output)
    assert {one["kind"]: one["what"] for one in seen["events"]} == {
        "depot": ["created"],
        "vehicle": ["status_changed", "closed"],
    }
    sold = {"kind": "vehicle", "what": "closed"}
    of_van: dict[str, Any] = {"do": "create", "ref": str(van)}
    refused: list[dict[str, Any]] = [
        of_van | {"events": [{"kind": "vehicle", "what": "created"}]},
        of_van | {"events": [{"kind": "trip", "what": "done"}]},
        of_van | {"events": [sold], "link": {"kind": "trip"}},
        of_van | {"events": [sold], "link": {"kind": "depot", "open": True}},
        of_van | {"events": [sold], "open_only": True},
        of_van | {"events": []},
        {"do": "create", "list_kind": "depot", "events": [sold]},
        {"do": "create", "events": [sold]},
        of_van | {"list_kind": "vehicle", "events": [sold]},
    ]
    for call in refused:
        assert (await _asked(vans, anna, **call)).rendered_component is None, call
    offered = await _asked(vans, anna, **of_van, events=[sold], link={"kind": "depot"})
    assert offered.rendered_component is not None


async def test_what_only_their_own_login_shows_they_set_up_on_the_page(chart: Chart) -> None:
    """Without the login nobody would ever be told, and only the page has its tick."""
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna", "support")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    said = await _asked(chart, anna, do="create", ref=str(firm), events=[NEW])
    assert said.rendered_component is None
    assert "own login" in said.output and _inside(said.output)["on"]["name"] == "Solar21"


async def test_no_card_when_they_have_as_many_as_they_can(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store, "MOST_WATCHES", 1)
    anna = await chart.person("anna", "support")
    prepared = await _asked(chart, anna, **ON_TICKETS)
    assert prepared.rendered_component is not None
    await _made(chart, listKind="ticket")
    said = await _asked(chart, anna, **ON_TICKETS)
    assert said.rendered_component is None and "as many watches as they can" in said.output
    # Nor does a card from before get past it.
    status, _ = await _make(chart, listKind="ticket")
    assert status == 409


# ------------------------------------------------------------------------------ the list


async def test_the_list_says_what_the_page_shows(chart: Chart) -> None:
    firm = await chart.ref("Solar21")
    order = await chart.ref("S1 hidden", "sale.order")
    anna = await chart.person("anna", "contacts", "support", "sales")
    ids = [
        (await _made(chart, listKind="ticket", openOnly=True))["id"],
        (await _made(chart, refId=str(firm), name="Solar news"))["id"],
        (await _made(chart, refId=str(order), events=[{"kind": "order", "what": "confirmed"}]))[
            "id"
        ],
    ]
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.delete(await db.get_one(m.WorldRef, order))
    said = await _asked(chart, anna, do="list")
    gone, thing, tickets = _inside(said.output)["watches"]
    assert [tickets["watch"], thing["watch"], gone["watch"]] == ids
    assert (tickets["list_kind"], tickets["open_only"], tickets["state"]) == ("ticket", True, "on")
    assert (thing["on"]["name"], thing["on"]["ref"]) == ("Solar21", str(firm))
    assert (thing["called"], thing["events"]) == ("Solar news", [NEW])
    assert gone["state"] == "nothing_found" and "on" not in gone
    assert "S1 hidden" not in said.output and said.rendered_component is None


async def test_the_run_is_marked_with_what_it_was_told(chart: Chart) -> None:
    """That somebody watches a thing is theirs alone, also in what is handed on."""
    firm = await chart.ref("Solar21")
    anna, oscar = await chart.person("anna", "contacts", "support"), await _oscar(chart)
    made = await _made(chart, refId=str(firm))
    calls: list[dict[str, Any]] = [
        {"do": "list"},
        {"do": "end", "watch": made["id"]},
        {"do": "create", "ref": str(firm), "events": [NEW]},
        # No card, but the answer names the thing.
        {"do": "create", "ref": str(firm), "events": []},
        ON_TICKETS,
    ]
    for call in calls:
        run_id = await _run_of(chart, oscar, anna)
        await _calls(chart, run_id, oscar, **call)
        marks = entries_of(await _context(chart, run_id))
        assert {OWN_MARK(anna), chart.entry("contacts")} <= set(marks), call


async def test_the_audit_does_not_say_that_somebody_watches(chart: Chart) -> None:
    anna = await chart.person("anna", "support")
    await _asked(chart, anna, **ON_TICKETS)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        rows = (await db.scalars(select(m.AuditEvent))).all()
    assert not [one for one in rows if "watch" in f"{one.action} {one.resource}"]


async def test_its_words_are_few() -> None:
    [tool] = [one for one in MAP_TOOLS if one.name == WATCH]
    assert WATCH not in WORLD_TOOL_NAMES
    assert len(tool.description) < 900
    assert not {"name", "task", "own_login", "agent_id"} & tool.parameters["properties"].keys()
