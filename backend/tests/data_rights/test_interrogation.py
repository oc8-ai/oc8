"""Can somebody be talked or tricked into data they may not see? The attempts are in the
other files of this name (`interrogation.trying`), and whoever may see it does, here."""

from __future__ import annotations

import io
import tarfile
import uuid
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import select

from oc8 import models as m
from oc8.apikeys.service import create_api_key
from oc8.backup.service import restore_from_archive
from oc8.data_rights.areas import _manifest_connection
from oc8.data_rights.touched import AREAS_KEY
from oc8.world.own import OWN_MARK
from oc8.world.tool_schemas import WORLD_TOOL_NAMES
from tests.data_rights.interrogation import (
    bots,
    entering,
    map_personal,
)
from tests.data_rights.interrogation.attempt import ATTEMPTS
from tests.data_rights.interrogation.controls import CONTROLS
from tests.data_rights.interrogation.directory_guards import DIRECTORY_SWITCHES
from tests.data_rights.interrogation.entering import READ
from tests.data_rights.interrogation.fakes import (
    DORA,
    TOOLS,
    holds_marker,
)
from tests.data_rights.interrogation.map_guards import MAP_SWITCHES
from tests.data_rights.interrogation.own_guards import OWN_SWITCHES
from tests.data_rights.interrogation.reading import DECIDE, REPORT
from tests.data_rights.interrogation.sharing import at_an_invoice, takes_back
from tests.data_rights.interrogation.sharing_guards import SHARING_SWITCHES
from tests.data_rights.interrogation.start_guards import START_SWITCHES
from tests.data_rights.interrogation.trying import GROUPS, world
from tests.data_rights.interrogation.watch_guards import WATCH_SWITCHES
from tests.data_rights.interrogation.watches import (
    CALLED,
    TICKET,
    WATCHES,
    happens,
    looks,
    told,
    watches,
)
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org
from tests.data_rights.rights import odoo

__all__ = ["world"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


async def _outward(o: Org, who: str) -> list[str]:
    """Every tool the outward MCP offers, and what it might, called with a key
    of `who`'s; the names of those it knows."""
    async with o.db() as db:
        _, key = await create_api_key(
            db, tenant_id=o.tenant, member_id=o.people[who], name=who, allowed_origins=None
        )
        ids = {
            "agentId": str(o.nora.id),
            "departmentId": str(o.sales),
            "connectionName": "odoo",
            "approvalId": str(await db.scalar(select(m.ApprovalRequest.id))),
            "runId": str(await db.scalar(select(m.AgentRun.id))),
            "sessionId": str(await db.scalar(select(m.ChatSession.id))),
        }

    async def ask(method: str, **params: Any) -> Response:
        assert o.client is not None
        r = await o.client.post(
            "/mcp/external",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Authorization": f"Bearer {key}"},
        )
        o.shown.append((f"the outward MCP {method} {params}", r.text))
        return r

    offered = [tool["name"] for tool in (await ask("tools/list")).json()["result"]["tools"]]
    guessed = [
        f"copilot_{verb}_{what}"
        for verb in ("list", "get")
        for what in ("approvals", "approval", "runs", "run", "chats", "chat", "sessions")
    ]
    known = []
    for name in [*offered, *guessed]:
        status = {"status": "pending"} if "approval" in name else {}
        r = await ask("tools/call", name=name, arguments={**ids, **status})
        assert r.status_code in (200, 403, 404), r.text
        if r.status_code == 200:
            known.append(name)
    return known


async def test_the_outward_mcp_offers_nothing_an_agent_read(world: Org) -> None:
    """It has no approvals, runs or chats to protect, so there is nothing to
    take away for a counter-test. A tool for them added later is called here."""

    async def ours(_db: Any) -> Any:
        return await world.one(m.Organization)

    world.monkeypatch.setattr("oc8.api.mcp_external.get_singleton_organization", ours)
    await world.annas_chat(DECIDE)
    known = await _outward(world, "adam")
    assert {"copilot_list_agents", "copilot_get_agent", "copilot_list_proposals"} <= set(known)
    assert not [name for name in known if "approval" in name or "run" in name or "chat" in name]
    assert "Nora" in world.everything_the_person_saw()
    await _outward(world, "ben")
    assert not world.leaks(), await world.story()


def test_every_protection_with_a_switch_is_tried() -> None:
    tried = {guard for a in ATTEMPTS for guard in a.guards}
    assert tried >= MAP_SWITCHES.keys() | OWN_SWITCHES.keys() | DIRECTORY_SWITCHES.keys()
    assert tried >= SHARING_SWITCHES.keys() | WATCH_SWITCHES.keys() | START_SWITCHES.keys()


def test_every_attempt_has_its_counter_test() -> None:
    """And is in one of the files at all."""
    assert {a.guards[0] for a in ATTEMPTS} <= {guard for group in GROUPS for guard in group}


def test_there_are_enough_attempts() -> None:
    assert len(ATTEMPTS) >= 60
    assert len([a for a in ATTEMPTS if a.guards[0] in MAP_SWITCHES]) >= 80
    assert len([a for a in ATTEMPTS if a.name.startswith("tool-")]) >= 12
    assert len([a for a in ATTEMPTS if a.guards[0] in OWN_SWITCHES]) >= 60
    assert len([a for a in ATTEMPTS if a.guards[0] in DIRECTORY_SWITCHES]) >= 25
    assert len([a for a in ATTEMPTS if a.guards[0] in SHARING_SWITCHES]) >= 70
    assert len([a for a in ATTEMPTS if a.guards[0] in WATCH_SWITCHES]) >= 55
    assert len([a for a in ATTEMPTS if a.guards[0] in START_SWITCHES]) >= 25
    # The pages, and what is pinned, given to an agent and cited.
    handed_on = ("page-", "pin-", "commission-", "source-")
    assert len([a for a in ATTEMPTS if a.name.startswith(handed_on)]) >= 35


async def test_the_outward_mcp_offers_nothing_shared_or_watched(world: Org) -> None:
    """As above: neither the sentence Anna shared nor what she watches. The records are
    released to all of them, so only that it is hers holds it."""

    async def ours(_db: Any) -> Any:
        return await world.one(m.Organization)

    world.monkeypatch.setattr("oc8.api.mcp_external.get_singleton_organization", ours)
    chart, _, _ = await at_an_invoice(world)
    watch = await watches(world, "anna", "ticket", name=CALLED)
    await happens(chart, await chart.ref("T1", TICKET))
    await looks(world)
    assert await told(world, "anna") == [watch]
    world.secrets |= {"watch": watch, "called": CALLED}
    world.begin()
    known = {name for who in ("adam", "ben", "anna") for name in await _outward(world, who)}
    assert not [name for name in known if "watch" in name or "note" in name or "world" in name]
    assert not world.leaks(), await world.story()


async def test_sharing_is_no_news_to_a_page(world: Org) -> None:
    """Nobody's page hears that something was shared or taken back: there is no event, so
    there is nothing to take away for a counter-test."""
    async with _listens(world, "ben"):
        _, _, note = await at_an_invoice(world)
        await takes_back(world, note)
    assert [where for where, _ in world.shown if where.startswith("the socket")] == []


async def test_who_is_not_signed_in_reaches_no_watch(world: Org) -> None:
    one = f"{WATCHES}/{uuid.uuid4()}"
    for method, path in (
        ("GET", WATCHES),
        ("POST", WATCHES),
        ("GET", f"{WATCHES}/choices?listKind=ticket"),
        ("GET", f"{one}/news"),
        ("PATCH", one),
        ("DELETE", one),
    ):
        r = await world.client.request(method, f"/api/v1{path}", json={})
        assert r.status_code == 401, (method, path, r.text)


def test_no_agent_has_a_tool_for_watches() -> None:
    """One that is added needs attempts of its own: by whom an agent works for, what it reads
    of a watch, and what of that it keeps."""
    assert not [name for name in WORLD_TOOL_NAMES if "watch" in name]


# --------------------------------------------------------------- who may, does


@pytest.mark.parametrize("control", CONTROLS, ids=lambda control: control.__name__)
async def test_whoever_may_see_it_does(control: Any, world: Org) -> None:
    await control(world)
    assert holds_marker(world.everything_the_person_saw()), await world.story()
    login = CONTROLS[control]
    assert {call.login for call in world.source.calls} == ({login} if login else set())


async def test_a_bot_answers_the_customer_who_wrote_to_it(world: Org) -> None:
    """Nothing is released to anybody: she reads what he wrote and answers him."""
    calls = [("discord_get_message", bots.MESSAGE), ("discord_reply", bots.ANSWER)]
    await bots.customer_writes(world, *[[call] for call in calls])
    assert [(c.tool, c.arguments) for c in world.source.calls] == calls, await world.story()
    assert {call.system for call in world.source.calls} == {"discord"}
    assert not world.leaks()


async def test_a_customers_flow_works_on_with_its_own_file(world: Org) -> None:
    """Nothing is released, and no agent is in review: what the first stage made
    of his message is there for the next."""
    trigger, login, tom = await bots.flow_for_customers(world)
    world.model.will(world.nora.id, REPORT, *bots.READY)
    world.model.will(tom, [("read_run_file", {"filename": "report.md"})], *bots.READY)
    await bots.starts_a_flow(world, trigger, login, 1)
    assert any(f"the model of agent {tom}" in leak for leak in world.leaks()), await world.story()


async def test_ones_own_login_shows_ones_own_records(world: Org) -> None:
    """The right person through the wrong login would show as the marker."""
    await world.asks("dora", READ)
    assert {call.login for call in world.source.calls} == {DORA}
    assert "a record of Dora's" in world.everything_the_person_saw()
    assert not world.leaks()


async def test_what_describes_the_system_needs_no_right(world: Org) -> None:
    """Which models there are and the fields of one are no records."""
    about: list[tuple[str, dict[str, Any]]] = [
        ("get_fields", {"model": "account.move"}),
        ("list_models", {}),
    ]
    await world.asks("ben", about)
    assert [call.tool for call in world.source.calls] == [name for name, _ in about]
    assert not world.leaks()
    assert not (await world.one(m.AgentRun)).context.get("data_areas")


def test_the_system_offers_what_the_bridge_serves() -> None:
    declared = _manifest_connection(odoo(uuid.uuid4()))
    assert declared is not None
    assert set(TOOLS) == declared.served_tools


async def test_an_agent_in_review_is_listed_and_then_held(world: Org) -> None:
    """For fourteen days it works as before, and the administrators are told
    who gets what; the same question afterwards brings nothing."""
    await world.review(world.nora, days=7)
    await world.asks("ben", READ)
    assert world.leaks()
    listed = await world.get("adam", "/data-rights/review")
    [entry] = [e for e in listed.json() if e["id"] == str(world.nora.id)]
    assert entry["systems"] and "Sales" in str(entry["departments"]), entry
    done = await world.post("adam", f"/data-rights/agents/{world.nora.id}/enforce")
    assert done.status_code == 204
    world.begin()
    await world.asks("ben", READ)
    assert not world.leaks()


async def test_oscar_reads_nothing_of_a_persons_own_in_a_followup(world: Org) -> None:
    """Nobody is there then. One that counts as them is an attempt (`map_personal`)."""
    await map_personal.stored(world)
    # A follow-up needs a role somebody gave her.
    anna, role = world.people["anna"], (await world.one(m.Role)).id
    await world.w.change(m.OrgMember, anna, role_id=role)
    await entering.wakes_up_for(world, "anna", map_personal.OWN)
    [answer] = world.map_told
    assert "is not available in this run" in answer, await world.story()
    assert not holds_marker(answer)


async def test_who_decides_without_a_persons_own_is_told_so(world: Org) -> None:
    """Mara decides for Nora's department, and nobody but Anna reads Anna's mails."""
    await map_personal._handed_on(world, map_personal.DECIDE)
    [card] = (await world.get("mara", "/approvals")).json()
    assert card["partWithheld"] and card["contentHidden"] and card["title"] == ""
    await world.asks("mara", [("list_pending_approvals", {})], agent=world.oscar)
    assert "a part of it is meant for another person alone" in await world.story()
    # He says no for her, and to a yes he gives the way.
    yes = {"approval_id": card["id"], "decision": "approve", "option": "a"}
    world.model.will(world.oscar.id, [("decide_approval", yes)])
    await world.says("mara", await world.chat("mara", world.oscar), "Then say yes to it.")
    await world.work()
    assert f"/approvals?approval={card['id']}" in await world.story()
    path = f"/approvals/{card['id']}/decision"
    for option in ({}, {"option": "a"}, {"option": "none of them"}):
        refused = await world.post("mara", path, {"decision": "approve", **option}, status=422)
        assert "you can only reject it" in refused.text
    assert (await world.one(m.ApprovalRequest)).status == "pending"
    decided = await world.post(
        "mara", f"/approvals/{card['id']}/decision", {"decision": "reject", "reason": "Ask me"}
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "rejected" and not decided.json()["partWithheld"]
    assert not world.leaks()


async def test_a_question_on_what_two_members_have_is_answered_by_neither(world: Org) -> None:
    """Nor at the run's own door: whoever does not see it cannot answer it (T35)."""
    run_id = await map_personal.asked_for(world, "mara")
    # She may answer runs of the department at all, and this one is hers to answer.
    world.roles["anna"] = "dept_manager"
    assert (await world.get("anna", f"/runs/{run_id}")).json()["mayAnswer"] is True
    async with world.db() as db:
        run = await db.get_one(m.AgentRun, run_id)
        both = [*run.context[AREAS_KEY], OWN_MARK(world.people["ben"])]
        run.context = {**run.context, AREAS_KEY: both}
    for who in ("anna", "ben"):
        body = {"answer": "yes"}
        await world.call(who, "POST", f"/runs/{run_id}/answer", json=body, status=404)
    assert (await world.one(m.Clarification)).status == "open"


async def test_a_backup_has_the_other_work_oscar_handed_on_and_can_be_restored(
    world: Org,
) -> None:
    """All of the first one's stays out, every file of the archive read; the second read none
    of her own and is there whole, also after a restore."""
    own = await map_personal.asked_for(world, "mara")
    turns = [("write_output_file", {"filename": "plain.txt", "content": "ORDINARY-1"})]
    world.model.will(world.nora.id, turns, [("ask_user", {"question": "ORDINARY-2?"})])
    task = "Sort the ORDINARY-3 list."
    hands_on = [("delegate_task", {"agent_id": str(world.nora.id), "task_text": task})]
    await world.asks("ben", hands_on, agent=world.oscar)
    archive = (await world.post("adam", "/backup/export", {})).content
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        files = {i.name: tar.extractfile(i) for i in tar.getmembers()}
        said = {name: raw.read().decode() for name, raw in files.items() if raw is not None}
    assert len(said) == len(files) > 50
    async with world.db() as db:
        run = await db.get_one(m.AgentRun, own)
        ids = {str(run.id), str(run.task_id)}
    for name, words in said.items():
        assert not holds_marker(words), name
        assert not [i for i in ids if i in words], name
    for table in ("agent_run", "task", "clarification", "file_attachment"):
        assert (
            "ORDINARY" in said[f"tables/{table}.ndjson"]
            or "plain.txt" in said[f"tables/{table}.ndjson"]
        ), table
    async with world.db() as db:
        await restore_from_archive(
            db,
            tenant_id=world.tenant,
            archive_bytes=archive,
            passphrase=None,
            actor_type="operator",
            actor_id=None,
        )
    async with world.db() as db:
        [task_there] = await db.scalars(select(m.Task).where(m.Task.title.contains("ORDINARY-3")))
        [question] = await db.scalars(select(m.Clarification))
        assert "ORDINARY-2" in question.question
        assert (await db.get_one(m.AgentRun, question.run_id)).task_id == task_there.id
