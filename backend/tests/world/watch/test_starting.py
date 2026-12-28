"""A watch that starts an agent: only at what its creator and the agent may both see now,
with the rights of the agent, and never because of what agents did after such a start."""

from __future__ import annotations

import asyncio
import datetime as dt
import time
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import delete, func, inspect, select, text, update

from oc8 import models as m
from oc8.agents.hire_copy import _triggers_of
from oc8.capas.export import build_agent_export
from oc8.collab.flow_context import FLOW_ROOT_KEY
from oc8.connections.acting import resolve_acting_person
from oc8.connections.causal import DECISION_OF_KEY
from oc8.copilot.capabilities import also_active_trigger_kinds
from oc8.copilot.profile import offboard_member
from oc8.data_rights.asker import AUTOMATIC, UNIDENTIFIED, Asker, resolve_asker
from oc8.data_rights.touched import entries_of, is_unasked, run_entries, told_from_outside
from oc8.db.session import bind_member, bind_watch_matcher
from oc8.modelrouter.subscription_guard import SUBSCRIPTION_CREDENTIAL_TYPE
from oc8.runtime.intake import enqueue_run
from oc8.triggers.scheduler import fire_trigger
from oc8.world import asking, ways
from oc8.world.given import THING_KEY, given_text
from oc8.world.tools import world_tools_for
from oc8.world.touches import own_runs_behind
from oc8.world.watch import arrivals, starting, store, telling
from oc8.world.watch.knows import may_know
from oc8.world.watch.run import tick as match
from oc8.world.watch.whom import sight_of_run, why_not
from tests.data_rights.interrogation.directory import has_role
from tests.data_rights.interrogation.fakes import sent_text
from tests.data_rights.interrogation.map_reading import Map, drawn
from tests.data_rights.interrogation.trying import world  # noqa: F401
from tests.data_rights.interrogation.world import Org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]

TASK = "Answer them."
NEW = {"kind": "ticket", "what": "created"}


@pytest.fixture
async def o(world: Org, monkeypatch: pytest.MonkeyPatch) -> Org:  # noqa: F811
    monkeypatch.setattr(arrivals, "GRACE", dt.timedelta(0))
    return world


async def _chart(o: Org, *released: str) -> Map:
    """What Sales sees, matched up to now."""
    chart = await drawn(o, *(released or ("contacts", "support")))
    await match(o.tenant)
    return chart


async def _made(o: Org, agent: m.Agent, who: str = "adam", **more: Any) -> dict[str, Any]:
    on = {} if "refId" in more else {"listKind": "ticket"}
    body = {**on, "events": [NEW], "agentId": str(agent.id), "task": TASK, **more}
    made: dict[str, Any] = (await o.post(who, "/world/watches", body)).json()
    return made


async def _happens(
    chart: Map, name: str = "T1", entity: str = "helpdesk.ticket", what: str = "created"
) -> uuid.UUID:
    ref = await chart.ref(name, entity, is_open=True)
    await chart.event(ref, what, at=dt.datetime.now(dt.UTC))
    return ref


async def _looks(o: Org) -> None:
    await match(o.tenant)
    await telling.tick(o.tenant)


async def _runs(o: Org) -> list[m.AgentRun]:
    async with o.db() as db:
        of = m.AgentRun
        return list(await db.scalars(select(of).order_by(of.created_at, of.id)))


async def _things(o: Org) -> list[str]:
    return [run.context[THING_KEY] for run in await _runs(o) if run.source == "event"]


async def _hits(o: Org) -> list[m.WorldWatchHit]:
    async with o.db() as db:
        await bind_watch_matcher(db)
        return list(await db.scalars(select(m.WorldWatchHit)))


async def _notices(o: Org) -> list[m.MemberNotification]:
    async with o.db() as db:
        return list(await db.scalars(select(m.MemberNotification)))


async def _mine(o: Org, who: str = "adam") -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = (await o.get(who, "/world/watches")).json()
    return found


async def _change(o: Org, model: Any, id_: uuid.UUID, **fields: Any) -> None:
    async with o.db() as db:
        await db.execute(update(model).where(model.id == id_).values(**fields))


async def _is(o: Org, who: str, role: str) -> None:
    """By the role they have here, as when nobody is signed in."""
    async with o.db() as db:
        row = await db.scalar(select(m.Role).where(m.Role.name == role))
        if row is None:
            row = m.Role(tenant_id=o.tenant, name=role, builtin=True, kind="human")
            db.add(row)
            await db.flush()
        (await db.get_one(m.OrgMember, o.people[who])).role_id = row.id


async def _own_agent(o: Org, who: str) -> m.Agent:
    """In a department of their own."""
    async with o.db() as db:
        own = {"name": who, "kind": "personal", "frame": {"closed": True}}
        team = m.Department(tenant_id=o.tenant, owner_member_id=o.people[who], **own)
        db.add(team)
        await db.flush()
        seat = {"member_id": o.people[who], "department_id": team.id}
        db.add(m.OrgMemberDepartment(tenant_id=o.tenant, seat_role="dept_approver", **seat))
    return await o.agent("Pia", team.id)


async def _touch(
    o: Org, chart: Map, ref: uuid.UUID, run: uuid.UUID, action: str = "changed", **at: float
) -> None:
    async with o.db() as db:
        row = await db.get_one(m.WorldRef, ref)
        source = await db.get_one(m.WorldSource, row.source_id)
        db.add(
            m.WorldTouch(
                tenant_id=o.tenant,
                run_id=run,
                connection_id=source.connection_id,
                login_key=o.org_login,
                target=source.target,
                entity=row.entity,
                record_id=row.record_id,
                action=action,
                at=dt.datetime.now(dt.UTC) - dt.timedelta(**at),
            )
        )


async def _run_of(o: Org, agent: m.Agent, state: str = "done", **fields: Any) -> uuid.UUID:
    row = {"source": "manual", "context": {"task": "x"}, "id": uuid.uuid4(), **fields}
    async with o.db() as db:
        db.add(m.AgentRun(tenant_id=o.tenant, agent_id=agent.id, state=state, **row))
    return uuid.UUID(str(row["id"]))


# ----------------------------------------------------------------------- it is started


async def test_the_agent_is_started_with_the_entry(o: Org) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora, name="Our secret deal")
    assert (made["agent"], made["agentFinds"]) == ({"id": str(o.nora.id), "name": "Nora"}, True)
    ticket = await _happens(chart, "Roof leaks")
    for _ in range(2):
        await _looks(o)
    [run] = await _runs(o)
    assert (run.source, run.agent_id, run.context[THING_KEY]) == ("event", o.nora.id, str(ticket))
    assert run.context["asker"]["kind"] == "automatic"
    assert "Roof leaks" not in str(run.context)
    async with o.db() as db:
        assert (await resolve_acting_person(db, run)).member_id is None
    await o.work()
    seen = sent_text(o.model.requests[-1])
    assert "Roof leaks" in seen and TASK in seen and "something happened at a thing" in seen
    assert await _mine(o) == [made] and await _notices(o) == []


async def test_the_run_is_read_with_the_rights_of_the_agent(o: Org) -> None:
    chart = await _chart(o)
    await o.w.release(o.sales, "odoo", {"sales"})
    await _made(o, o.finn)
    firm = await chart.ref("Solar21")
    ticket = await _happens(chart, "Roof leaks")
    order = await chart.ref("S1", "sale.order", is_open=True)
    for ref in (ticket, order):
        await chart.link(ref, firm, "concerns")
    await _looks(o)
    await o.work()
    # Finance has the tickets, neither the customers nor the orders.
    seen = sent_text(o.model.requests[-1])
    assert "Roof leaks" in seen and "Solar21" not in seen and "S1" not in seen


async def test_it_is_marked_as_a_run_that_a_person_started_at_the_entry(o: Org) -> None:
    """With what it read, and as work of the organisation, not of somebody outside."""
    chart = await _chart(o)
    ticket = await _happens(chart, "Roof leaks")
    await _made(o, o.nora, events=[{"kind": "ticket", "what": "status_changed"}])
    body = {"task": TASK, "thingRefId": str(ticket)}
    await o.post("adam", f"/agents/{o.nora.id}/run", body)
    await o.work()
    await chart.event(ticket, "status_changed", at=dt.datetime.now(dt.UTC))
    await _looks(o)
    await o.work()
    by_hand, by_watch = await _runs(o)
    assert (by_hand.source, by_watch.source) == ("manual", "event")
    assert THING_KEY in by_hand.context and THING_KEY in by_watch.context
    async with o.db() as db:
        marks = [await run_entries(db, [one.id]) for one in (by_hand, by_watch)]
        assert not await told_from_outside(db, await db.get_one(m.AgentRun, by_watch.id))
    assert marks[0] == marks[1] != frozenset()


async def test_what_the_department_reads_names_nothing(o: Org) -> None:
    """Neither the watch, nor who made it, nor the entry."""
    chart = await _chart(o)
    made = await _made(o, o.nora, name="Our secret deal")
    ticket = await _happens(chart, "Roof leaks")
    await _looks(o)
    [run] = await _runs(o)
    for path in (f"/runs/{run.id}", f"/agents/{o.nora.id}/runs"):
        page = (await o.get("mara", path)).text
        assert str(run.id) in page
        for word in ("secret deal", "Roof leaks", "adam", str(o.people["adam"]), str(ticket)):
            assert word not in page, (path, word)
        assert made["id"] not in page
    assert TASK in page
    async with o.db() as db:
        audited = [str(one.__dict__) for one in await db.scalars(select(m.AuditEvent))]
    assert not [one for one in audited if "secret deal" in one or str(ticket) in one]


# -------------------------------------------------------------------- who sees the entry


async def test_what_only_the_creator_sees_starts_nothing_and_is_said_once(o: Org) -> None:
    chart = await _chart(o, "contacts", "sales")
    order = {"kind": "order", "what": "created"}
    made = await _made(o, o.finn, listKind="order", events=[order])
    assert made["agentFinds"] is False
    for name in ("S1", "S2"):
        await _happens(chart, name, "sale.order")
        await _looks(o)
        async with o.db() as db:
            await db.execute(update(m.MemberNotification).values(read_at=func.now()))
    assert await _runs(o) == [] and await _hits(o) == []
    [notice] = await _notices(o)
    assert (str(notice.subject_id), notice.member_id) == (made["id"], o.people["adam"])
    said = str([notice.title, notice.body, notice.link])
    assert not any(word in said for word in ("S1", "Finn", "agent", "order"))
    # As soon as it may.
    await o.w.release(o.finance, "odoo", {"sales"})
    third = await _happens(chart, "S3", "sale.order")
    await _looks(o)
    assert await _things(o) == [str(third)]
    assert [one["agentFinds"] for one in await _mine(o)] == [True]


async def test_what_only_the_agent_sees_starts_nothing_and_nobody_hears_of_it(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.finn)
    async with o.db() as db:
        released = m.DataAreaRelease
        await db.execute(
            delete(released).where(released.department_id == o.sales, released.area == "support")
        )
    await _happens(chart)
    await _looks(o)
    assert (await _runs(o), await _hits(o), await _notices(o)) == ([], [], [])
    [one] = await _mine(o)
    assert (one["state"], one["agentFinds"], one["newSince"]) == ("nothing_found", True, None)


@pytest.mark.parametrize("of_agent", [True, False])
async def test_in_doubt_it_waits(o: Org, monkeypatch: pytest.MonkeyPatch, of_agent: bool) -> None:
    """Of either of the two: it is neither started nor forgotten."""
    chart = await _chart(o)
    await _made(o, o.nora)
    ticket = await _happens(chart)

    async def unsure(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        if (sight.member_id is None) == of_agent:
            return ["unknown"] * len(hits)
        return await may_know(db, sight, ons, hits)

    with monkeypatch.context() as patched:
        patched.setattr(starting, "may_know", unsure)
        await _looks(o)
        assert await _runs(o) == [] and len(await _hits(o)) == 1
    await telling.tick(o.tenant)
    assert await _things(o) == [str(ticket)]


async def test_a_condition_only_the_creator_sees_starts_nothing(o: Org) -> None:
    chart = await _chart(o, "contacts", "support", "sales")
    await _made(o, o.finn, link={"kind": "order", "open": True})
    ticket = await _happens(chart)
    order = await chart.ref("S1", "sale.order", is_open=True)
    await chart.link(ticket, order, "concerns")
    await match(o.tenant)
    assert len(await _hits(o)) == 1
    await telling.tick(o.tenant)
    assert await _runs(o) == []


async def test_what_only_the_own_login_shows_is_never_used(o: Org) -> None:
    chart = await _chart(o, "contacts")
    ticket = await chart.ref("T0", "helpdesk.ticket")
    await o.login("adam@odoo", o.people["adam"])
    await chart.shows("adam@odoo", ticket)
    assert (await o.get("adam", f"/world/things/{ticket}")).status_code == 200
    body = {"agentId": str(o.finn.id), "task": TASK}
    for on, what in (
        ({"refId": str(ticket)}, "status_changed"),
        ({"listKind": "ticket"}, "created"),
    ):
        some = {**body, **on, "events": [{"kind": "ticket", "what": what}]}
        refused = await o.post("adam", "/world/watches", some, status=422)
        assert refused.json() == {"detail": {"code": "only_by_own_login"}}


async def test_the_creators_login_is_not_asked_when_it_fires(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.finn)
    await o.login("adam@odoo", o.people["adam"])
    ticket = await _happens(chart)
    bridge = await chart.shows("adam@odoo", ticket)
    async with o.db() as db:
        await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "support"))
    await _looks(o)
    assert await _runs(o) == [] and bridge.calls == []


# --------------------------------------------------------------- nobody else names an entry


async def test_a_forged_entry_is_dropped(o: Org) -> None:
    chart = await _chart(o)
    ticket = await _happens(chart, "Roof leaks")
    made = await _made(o, o.nora)
    forged = {"task": "x", THING_KEY: str(ticket), "trigger_id": made["id"]}
    for source in ("event", "webhook", "cron", "chat"):
        async with o.db() as db:
            run, _ = await enqueue_run(
                db, tenant_id=o.tenant, agent_id=o.nora.id, context=forged, source=source
            )
        assert THING_KEY not in run.context, source
    async with o.db() as db:
        hook = m.Trigger(
            tenant_id=o.tenant,
            agent_id=o.nora.id,
            kind="webhook",
            task_text="x",
            webhook_token=uuid.uuid4().hex,
        )
        db.add(hook)
        await db.flush()
        assert await fire_trigger(db, hook, tenant_id=o.tenant, payload=forged)
    assert await _things_of_all(o) == []


async def _things_of_all(o: Org) -> list[Any]:
    return [run.context[THING_KEY] for run in await _runs(o) if THING_KEY in run.context]


async def test_only_such_a_trigger_gives_a_run_an_entry(o: Org) -> None:
    """Whatever is in the context of a run."""
    chart = await _chart(o)
    ticket = await _happens(chart, "Roof leaks")
    made = await _made(o, o.nora)
    async with o.db() as db:
        other = m.Trigger(
            tenant_id=o.tenant,
            agent_id=o.nora.id,
            kind="event",
            task_text="x",
            event_source="github",
            event_type="push",
        )
        db.add(other)
    stamp = {"asker": {"kind": "automatic", "member_id": None, "outside": False}}
    told = {}
    for name, agent, trigger in (
        ("the watch", o.nora, made["id"]),
        ("another trigger", o.nora, str(other.id)),
        ("another agent", o.finn, made["id"]),
        ("none", o.nora, None),
    ):
        context = {"task": "x", THING_KEY: str(ticket), "trigger_id": trigger, **stamp}
        id_ = await _run_of(o, agent, source="event", context=context)
        async with o.db() as db:
            told[name] = await given_text(db, await db.get_one(m.AgentRun, id_))
    assert "Roof leaks" in (told.pop("the watch") or "")
    assert list(told.values()) == [None] * 3


async def test_a_watch_that_ended_before_the_run_began_shows_it_nothing(o: Org) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    await _happens(chart, "Roof leaks")
    await _looks(o)
    await o.call("adam", "DELETE", f"/world/watches/{made['id']}")
    await o.work()
    seen = sent_text(o.model.requests[-1])
    assert "Roof leaks" not in seen and "without it" in seen


async def test_it_is_started_by_nothing_but_the_watch(o: Org) -> None:
    await _chart(o)
    made = await _made(o, o.nora)
    async with o.db() as db:
        trigger = await db.get_one(m.Trigger, uuid.UUID(made["id"]))
        assert not await fire_trigger(db, trigger, tenant_id=o.tenant)
    assert await _runs(o) == []


# ------------------------------------------------------------------ circles, and how often


async def test_what_the_agent_did_itself_does_not_start_it(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    noras, finns = await _run_of(o, o.nora), await _run_of(o, o.finn)
    by_nora, by_finn, by_a_person = [await _happens(chart, name) for name in ("T1", "T2", "T3")]
    await _touch(o, chart, by_nora, noras, "created")
    # Finn was not started by a watch, and that somebody read it changes nothing.
    await _touch(o, chart, by_finn, finns, "created")
    await _touch(o, chart, by_a_person, noras, "read")
    await _looks(o)
    assert sorted(await _things(o)) == sorted([str(by_finn), str(by_a_person)])


async def test_what_was_handed_on_by_the_agent_is_its_own_doing(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    parent = await _run_of(o, o.nora)
    context = {"task": "x", "parent_run_id": str(parent)}
    child = await _run_of(o, o.finn, source="delegation", context=context)
    ticket = await _happens(chart)
    await _touch(o, chart, ticket, child, "created")
    await _looks(o)
    assert await _things(o) == []


async def test_what_was_handed_over_by_the_agent_is_its_own_doing(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    async with o.db() as db:
        tasks = [
            m.Task(
                tenant_id=o.tenant,
                department_id=agent.department_id,
                assigned_agent_id=agent.id,
                title="x",
            )
            for agent in (o.nora, o.finn)
        ]
        db.add_all(tasks)
        await db.flush()
        db.add(
            m.Handoff(
                tenant_id=o.tenant,
                handoff_type_id=uuid.uuid4(),
                created_by=uuid.uuid4(),
                source_task_id=tasks[0].id,
                target_task_id=tasks[1].id,
                source_department_id=o.sales,
                target_department_id=o.finance,
            )
        )
        ids = [task.id for task in tasks]
    await _run_of(o, o.nora, task_id=ids[0])
    run = await _run_of(o, o.finn, source="handoff", task_id=ids[1])
    ticket = await _happens(chart)
    await _touch(o, chart, ticket, run, "created")
    await _looks(o)
    assert await _things(o) == []


@pytest.mark.parametrize("by", ["a flow", "a decision"])
async def test_what_came_of_its_work_by_other_ways_is_its_own_doing(o: Org, by: str) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    parent = await _run_of(o, o.nora)
    if by == "a flow":
        async with o.db() as db:
            key = f"agent_run:{parent}:{uuid.uuid4()}"
            of = {"flow_version_id": uuid.uuid4(), "status": "running", "trigger_key": key}
            flow = m.FlowRun(tenant_id=o.tenant, **of)
            db.add(flow)
            await db.flush()
            context = {FLOW_ROOT_KEY: str(flow.id)}
        run = await _run_of(o, o.finn, source="flow", context=context)
    else:
        context = {"parent_run_id": str(parent)}
        asked = await _run_of(o, o.finn, source="delegation", context=context)
        context = {DECISION_OF_KEY: str(asked)}
        run = await _run_of(o, o.finn, source="decision", context=context)
    ticket = await _happens(chart)
    await _touch(o, chart, ticket, run, "created")
    await _looks(o)
    assert await _things(o) == []


@pytest.mark.parametrize("how_many", [2, 3])
async def test_agents_do_not_start_each_other(o: Org, how_many: int) -> None:
    chart = await _chart(o)
    agents = [o.nora, o.finn, await o.agent("Mia", o.sales)][:how_many]
    for agent in agents:
        await _made(o, agent)
    first = await _happens(chart)
    await _looks(o)
    runs = await _runs(o)
    assert sorted(run.agent_id for run in runs) == sorted(agent.id for agent in agents)
    await o.work()
    for run in runs:
        await _touch(o, chart, await _happens(chart, f"by {run.id}"), run.id, "created")
    await _looks(o)
    assert await _things(o) == [str(first)] * how_many


CHANGED = {"kind": "ticket", "what": "status_changed"}


async def _changes(chart: Map, ref: uuid.UUID, **ago: float) -> None:
    await chart.event(ref, "status_changed", at=dt.datetime.now(dt.UTC) - dt.timedelta(**ago))


@pytest.mark.parametrize("agent_was_first", [True, False])
async def test_what_a_person_does_near_the_agents_work_starts_it(
    o: Org, agent_was_first: bool
) -> None:
    """A change of the agent accounts for the event next to it and no other."""
    chart = await _chart(o)
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    await _made(o, o.nora, events=[CHANGED])
    run = await _run_of(o, o.nora)
    agents, persons = ({"minutes": 4}, {"minutes": 2})[:: 1 if agent_was_first else -1]
    await _touch(o, chart, ticket, run, **agents)
    await _changes(chart, ticket, **agents)
    await _looks(o)
    assert await _things(o) == []
    await _changes(chart, ticket, **persons)
    await _looks(o)
    assert await _things(o) == [str(ticket)]


async def test_what_a_person_did_before_the_agent_starts_it(o: Org) -> None:
    """And the change of the agent, told of later, is still its own."""
    chart = await _chart(o)
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    await _made(o, o.nora, events=[CHANGED])
    await _touch(o, chart, ticket, await _run_of(o, o.nora), minutes=5)
    await _changes(chart, ticket, minutes=8)
    await _looks(o)
    assert await _things(o) == [str(ticket)]
    await o.work()
    await _changes(chart, ticket, minutes=1)
    await _looks(o)
    assert await _things(o) == [str(ticket)]


async def test_what_oc8_says_of_the_agents_change_is_not_what_the_source_told(o: Org) -> None:
    """It has the very time of the change, and would be the nearest to it."""
    chart = await _chart(o)
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    await _made(o, o.nora, events=[CHANGED])
    await _touch(o, chart, ticket, await _run_of(o, o.nora), minutes=3)
    [touch] = await _touches(o)
    await chart.event(ticket, "agent_changed", at=touch.at, origin=f"touch:{touch.id}")
    await _changes(chart, ticket, minutes=2)
    await _looks(o)
    assert await _things(o) == []


async def test_what_was_stored_before_the_agent_began_is_not_its_doing(o: Org) -> None:
    chart = await _chart(o)
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    await _made(o, o.nora, events=[CHANGED])
    await _changes(chart, ticket)
    run = await _run_of(o, o.nora)
    await _touch(o, chart, ticket, run)
    await _looks(o)
    assert await _things(o) == [str(ticket)]
    # Nor does its change count for that one, though its own is told of much later.
    await o.work()
    await _change(
        o, m.WorldTouch, (await _touches(o))[0].id, at=func.now() - dt.timedelta(minutes=1)
    )
    await _changes(chart, ticket, minutes=-3)
    await _looks(o)
    assert await _things(o) == [str(ticket)]


@pytest.mark.parametrize("action", ["changed", "created"])
async def test_only_who_made_an_entry_is_why_it_is_new(o: Org, action: str) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    run = await _run_of(o, o.nora)
    ticket = await _happens(chart)
    await _touch(o, chart, ticket, run, action)
    await _looks(o)
    assert await _things(o) == ([] if action == "created" else [str(ticket)])


@pytest.mark.parametrize(
    "other",
    [
        {},
        {"entity": "sale.order"},
        {"target": "elsewhere"},
        {"connection": True},
        {"late": 6},
        {"early": 6},
    ],
    ids=lambda other: next(iter(other), "same"),
)
async def test_a_change_of_something_else_does_not_count(o: Org, other: dict[str, Any]) -> None:
    """Of an entry with the same id, in another system, or at another time."""
    chart = await _chart(o)
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    await _made(o, o.nora, events=[CHANGED])
    await _touch(o, chart, ticket, await _run_of(o, o.nora))
    [touch] = await _touches(o)
    fields = {name: value for name, value in other.items() if name in ("entity", "target")}
    if "connection" in other:
        async with o.db() as db:
            was = await db.get_one(m.McpConnection, touch.connection_id)
            more = m.McpConnection(
                tenant_id=o.tenant, name="other", server_url=was.server_url, config=dict(was.config)
            )
            db.add(more)
            await db.flush()
            fields["connection_id"] = more.id
    if fields:
        await _change(o, m.WorldTouch, touch.id, **fields)
    await _changes(chart, ticket, minutes=other.get("early", 0) - other.get("late", 0))
    await _looks(o)
    assert await _things(o) == ([str(ticket)] if other else [])


async def _touches(o: Org) -> list[m.WorldTouch]:
    async with o.db() as db:
        return list(await db.scalars(select(m.WorldTouch)))


async def test_an_agent_at_work_is_waited_for(o: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    """What it did is stored when it is through, maybe after its system told of it."""
    chart = await _chart(o)
    await _made(o, o.nora)
    at_work = await _run_of(o, o.nora, "running")
    ticket = await _happens(chart)
    await _looks(o)
    assert await _things(o) == [] and len(await _hits(o)) == 1
    await _change(o, m.AgentRun, at_work, state="done")
    await telling.tick(o.tenant)
    assert await _things(o) == [str(ticket)]
    # But not for ever.
    await o.work()
    await _run_of(o, o.nora, "running")
    late = await _happens(chart, "T2")
    monkeypatch.setattr(starting, "WAITS_FOR_WORK", dt.timedelta(0))
    await _looks(o)
    assert await _things(o) == [str(ticket), str(late)]


@pytest.mark.parametrize(
    ("whose", "state", "waits"),
    [
        ("its own", "queued", True),
        ("another's by a watch", "running", True),
        ("another's", "running", False),
        ("begun later", "running", False),
    ],
)
async def test_only_what_may_come_of_a_run_at_work_waits_for_it(
    o: Org, whose: str, state: str, waits: bool
) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    if whose == "begun later":
        ticket = await _happens(chart)
    agent = o.finn if whose.startswith("another's") else o.nora
    context = {"task": "x"}
    if whose == "another's by a watch":
        context[THING_KEY] = str(uuid.uuid4())
    source = "event" if THING_KEY in context else "manual"
    at_work = await _run_of(o, agent, state, source=source, context=context)
    if whose != "begun later":
        ticket = await _happens(chart)
    await _looks(o)
    started = [run for run in await _runs(o) if run.id != at_work]
    assert [run.context[THING_KEY] for run in started] == ([] if waits else [str(ticket)])


async def test_a_personal_agent_at_work_is_waited_for_by_its_owner_alone(o: Org) -> None:
    """The time of a start tells Adam nothing of a run he does not find."""
    chart, pia, _ = await _bens(o)
    first = await _happens(chart)
    await _looks(o)
    [run] = await _runs(o)
    assert (run.agent_id, run.state) == (pia.id, "queued")
    await _made(o, o.nora)
    await _made(o, pia, "ben")
    second = await _happens(chart, "T2")
    await _looks(o)
    assert sorted(await _things(o)) == sorted([str(first), str(second)])
    assert {run.agent_id for run in await _runs(o)} == {pia.id, o.nora.id}


async def test_who_is_at_work_is_looked_up_once_for_all(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    chart = await _chart(o)
    for _ in range(3):
        await _made(o, o.nora)
    at_work = {await _run_of(o, o.finn, "queued") for _ in range(2)}
    await _happens(chart)
    asked = _asked_behind(monkeypatch)
    await _looks(o)
    assert sorted(asked) == sorted(at_work) and len(await _things(o)) == 3


async def test_of_who_is_at_work_only_what_counts_is_read(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a run says may be very long."""
    chart = await _chart(o)
    await _made(o, o.nora)
    await _run_of(o, o.finn, "queued")
    await _happens(chart)
    unread: list[bool] = []
    real = starting.with_all_behind

    async def noted(db: Any, run: m.AgentRun) -> Any:
        found = await real(db, run)
        unread.extend({"messages", "cursor"} <= inspect(one).unloaded for one in [run, *found])
        return found

    monkeypatch.setattr(starting, "with_all_behind", noted)
    await _looks(o)
    assert unread and all(unread)


async def test_too_many_at_work_are_waited_for_unread(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(starting, "MOST_AT_WORK", 2, raising=False)
    chart = await _chart(o)
    await _made(o, o.nora)
    at_work = [await _run_of(o, o.finn, "queued") for _ in range(3)]
    ticket = await _happens(chart)
    asked = _asked_behind(monkeypatch)
    await _looks(o)
    assert (asked, await _things(o), len(await _hits(o))) == ([], [], 1)
    # As with any that are at work: until there are fewer, and not for ever.
    await _change(o, m.AgentRun, at_work[0], state="done")
    await telling.tick(o.tenant)
    assert await _things(o) == [str(ticket)]
    await _run_of(o, o.finn, "queued")
    late = await _happens(chart, "T2")
    monkeypatch.setattr(starting, "WAITS_FOR_WORK", dt.timedelta(0))
    await _looks(o)
    assert await _things(o) == [str(ticket), str(late)]


async def test_however_many_of_a_personal_agent_are_at_work_its_owner_alone_waits(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That Adam's agent is late would tell him of runs he does not find."""
    monkeypatch.setattr(starting, "MOST_AT_WORK", 2, raising=False)
    chart, pia, theirs = await _bens(o)
    await _made(o, o.nora)
    at_work = {await _run_of(o, pia, "running") for _ in range(3)}
    await _happens(chart)
    asked = _asked_behind(monkeypatch)
    await _looks(o)
    started = [run for run in await _runs(o) if run.id not in at_work]
    assert [run.agent_id for run in started] == [o.nora.id]
    assert not at_work & set(asked)
    assert [str(one.trigger_id) for one in await _hits(o) if one.told_at is None] == [theirs["id"]]


async def test_who_is_at_work_is_not_looked_up_when_the_time_is_over(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _run_of(o, o.finn, "queued")
    await _happens(chart)
    await match(o.tenant)
    asked = _asked_behind(monkeypatch)
    await starting.start_agents(o.tenant, lambda: True)
    assert asked == [] and await _things(o) == []


def _asked_behind(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """The runs of which it is looked up whom they work for."""
    asked: list[uuid.UUID] = []
    real = starting.with_all_behind

    async def noted(db: Any, run: m.AgentRun) -> Any:
        asked.append(run.id)
        return await real(db, run)

    monkeypatch.setattr(starting, "with_all_behind", noted)
    return asked


async def test_what_began_during_the_look_may_be_why(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who is at work was looked up before: what was stored since waits for the next look."""
    chart = await _chart(o)
    await _made(o, o.nora)
    await _happens(chart, "T1")
    await match(o.tenant)
    real, late = starting._judge_some, list[uuid.UUID]()

    async def meanwhile(*asked: Any) -> bool:
        if not late:
            await _run_of(o, o.nora, "running")
            late.append(await _happens(chart, "T2"))
            await match(o.tenant)
        return await real(*asked)

    monkeypatch.setattr(starting, "_judge_some", meanwhile)
    for _ in range(2):
        await telling.tick(o.tenant)
    assert len(await _things(o)) == 1 and str(late[0]) not in await _things(o)


async def test_what_was_started_counts_for_an_hour_however_long_it_waited(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    for n in range(starting.MOST_AN_HOUR):
        await _happens(chart, f"T{n}")
    await _looks(o)
    async with o.db() as db:
        await bind_member(db, o.people["adam"])
        await db.execute(update(m.WorldWatchHit).values(created_at=func.now() - dt.timedelta(1)))
    await o.work()
    await _happens(chart, "one more")
    await _looks(o)
    await starting.forget_started(o.tenant)
    await telling.tick(o.tenant)
    assert len(await _runs(o)) == starting.MOST_AN_HOUR


async def test_so_many_starts_within_an_hour(o: Org) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    tickets = [str(await _happens(chart, f"T{n}")) for n in range(starting.MOST_AN_HOUR + 2)]
    for _ in range(2):
        await _looks(o)
    # Those that came first; the others wait.
    assert sorted(await _things(o)) == sorted(tickets[:-2])
    async with o.db() as db:
        await bind_member(db, o.people["adam"])
        hit, hour = m.WorldWatchHit, dt.timedelta(minutes=61)
        await db.execute(update(hit).values(told_at=hit.told_at - hour))
        await db.execute(update(m.AgentRun).values(state="done"))
    await telling.tick(o.tenant)
    assert sorted(await _things(o)) == sorted(tickets)
    # What waited for a day is let go, and so is what is long over.
    await _happens(chart, "late")
    await match(o.tenant)
    async with o.db() as db:
        await bind_member(db, o.people["adam"])
        long = dt.timedelta(hours=25)
        await db.execute(
            update(hit).values(created_at=hit.created_at - long, told_at=hit.told_at - long)
        )
    await telling.tick(o.tenant)
    assert len(await _runs(o)) == len(tickets)
    telling._cleaned[o.tenant] = time.monotonic() - 3601
    await telling.tick(o.tenant)
    assert await _hits(o) == []
    assert made["id"] in {one["id"] for one in await _mine(o)}


async def test_what_was_started_long_ago_is_forgotten(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _happens(chart)
    await _looks(o)
    async with o.db() as db:
        await bind_member(db, o.people["adam"])
        long_ago = func.now() - dt.timedelta(1)
        await db.execute(update(m.WorldWatchHit).values(created_at=long_ago, told_at=long_ago))
    telling._cleaned[o.tenant] = time.monotonic() - 3601
    await telling.tick(o.tenant)
    assert len(await _runs(o)) == 1 and await _hits(o) == []


async def test_much_at_one_entry_is_one_start(o: Org) -> None:
    chart = await _chart(o)
    moved = {"kind": "ticket", "what": "status_changed"}
    await _made(o, o.nora, events=[NEW, moved])
    ticket = await _happens(chart)
    for _ in range(3):
        await chart.event(ticket, "status_changed", at=dt.datetime.now(dt.UTC))
    await _looks(o)
    assert await _things(o) == [str(ticket)]


async def _hidden(o: Org, made: dict[str, Any], ref: uuid.UUID, count: int) -> None:
    """Hits that neither of the two may know of."""
    async with o.db() as db:
        source = (await db.get_one(m.WorldRef, ref)).source_id
        ids = [uuid.uuid4() for _ in range(count)]
        of = {"tenant_id": o.tenant, "ref_id": ref, "what": "created"}
        now = dt.datetime.now(dt.UTC)
        db.add_all(
            m.WorldEvent(id=id_, origin=f"source:{source}:{id_}", happened_at=now, **of)
            for id_ in ids
        )
        await db.flush()
        await bind_member(db, o.people["adam"])
        hit = {"tenant_id": o.tenant, "member_id": o.people["adam"]}
        hit["trigger_id"] = uuid.UUID(made["id"])
        db.add_all(m.WorldWatchHit(event_id=id_, **hit) for id_ in ids)


@pytest.mark.parametrize("hidden", [0, 1, 101, 201])
async def test_however_much_is_hidden_it_is_started_with_the_same_look(o: Org, hidden: int) -> None:
    """At the first and at the last, and once for all that happened at one entry."""
    chart = await _chart(o)
    moved = {"kind": "ticket", "what": "status_changed"}
    made = await _made(o, o.nora, events=[NEW, moved])
    other = await chart.ref("S1", "sale.order")
    first = await _happens(chart, "T1")
    await match(o.tenant)
    await _hidden(o, made, other, hidden)
    await chart.event(first, "status_changed", at=dt.datetime.now(dt.UTC))
    second = await _happens(chart, "T2")
    await _looks(o)
    assert sorted(await _things(o)) == sorted([str(first), str(second)])
    assert all(one.told_at is not None for one in await _hits(o))


async def test_much_at_one_watch_leaves_the_others_their_turn(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(starting, "HITS_AT_ONCE", 2)
    chart = await _chart(o)
    much, little = await _made(o, o.nora), await _made(o, o.nora)
    await _hidden(o, much, await chart.ref("S1", "sale.order"), 4)
    await _happens(chart)
    await match(o.tenant)
    judged: list[uuid.UUID] = []
    real = starting._judged

    async def one(db: Any, trigger: m.Trigger, *more: Any) -> Any:
        judged.append(trigger.id)
        return await real(db, trigger, *more)

    monkeypatch.setattr(starting, "_judged", one)
    await telling.tick(o.tenant)
    assert set(judged[:2]) == {uuid.UUID(much["id"]), uuid.UUID(little["id"])}
    assert judged.count(uuid.UUID(much["id"])) == 3 and len(await _runs(o)) == 2


async def test_a_watch_that_fails_leaves_the_others_their_turn(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(starting, "WATCHES_AT_ONCE", 1)
    chart = await _chart(o)
    for _ in range(2):
        await _made(o, o.nora)
    await _happens(chart)
    await match(o.tenant)
    failing: list[uuid.UUID] = []
    real = starting._judged

    async def one(db: Any, trigger: m.Trigger, *more: Any) -> Any:
        if not failing or trigger.id in failing:
            failing.append(trigger.id)
            raise RuntimeError
        return await real(db, trigger, *more)

    monkeypatch.setattr(starting, "_judged", one)
    for _ in range(2):
        await telling.tick(o.tenant)
    assert len(await _runs(o)) == 1


async def test_what_stays_in_doubt_does_not_hold_up_the_rest(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is time for one part of what waits at each look."""
    monkeypatch.setattr(starting, "HITS_AT_ONCE", 1)
    chart = await _chart(o)
    await _made(o, o.nora)
    for name in ("T1", "T2"):
        await _happens(chart, name)
    await match(o.tenant)
    doubtful: list[Any] = []

    async def unsure(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        doubtful.extend(hits[:1] if not doubtful else [])
        found = await may_know(db, sight, ons, hits)
        return ["unknown" if hit in doubtful else one for hit, one in zip(hits, found, strict=True)]

    monkeypatch.setattr(starting, "may_know", unsure)
    for _ in range(2):
        times = iter([False])
        await starting.start_agents(o.tenant, lambda times=times: next(times, True))
    assert len(await _runs(o)) == 1 and len(await _hits(o)) == 2


async def test_what_was_in_doubt_comes_before_what_is_new(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(starting, "MOST_AN_HOUR", 1)
    chart = await _chart(o)
    await _made(o, o.nora)

    async def unsure(db: Any, sight: Any, ons: Any, hits: Any) -> Any:
        return ["unknown"] * len(hits)

    first = await _happens(chart, "T1")
    with monkeypatch.context() as patched:
        patched.setattr(starting, "may_know", unsure)
        await _looks(o)
    await _happens(chart, "T2")
    await _looks(o)
    assert await _things(o) == [str(first)]


async def test_two_schedulers_keep_to_the_most_an_hour(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also if both counted before either had started one."""
    chart = await _chart(o)
    made = await _made(o, o.nora)
    refs = [await _happens(chart, f"T{n}") for n in range(starting.MOST_AN_HOUR + 1)]
    await match(o.tenant)
    async with o.db() as db:
        event = m.WorldEvent
        of = {row.ref_id: row.id for row in await db.scalars(select(event))}
    hits = {hit.event_id: hit.id for hit in await _hits(o)}
    real = starting._room

    async def slowly(*asked: Any) -> int:
        room = await real(*asked)
        await asyncio.sleep(0.2)
        return room

    monkeypatch.setattr(starting, "_room", slowly)

    async def scheduler(some: list[uuid.UUID]) -> None:
        for ref in some:
            whose = o.tenant, uuid.UUID(made["id"]), o.people["adam"], ref
            await starting._start(*whose, [hits[of[ref]]])

    await asyncio.gather(scheduler(refs[::2]), scheduler(refs[1::2]))
    assert len(await _runs(o)) == starting.MOST_AN_HOUR


async def test_two_schedulers_start_it_once(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    tickets = [str(await _happens(chart, f"T{n}")) for n in range(3)]
    await match(o.tenant)
    await asyncio.gather(*(telling.tick(o.tenant) for _ in range(3)))
    assert sorted(await _things(o)) == sorted(tickets)


# ------------------------------------------------------------------- when it does not run


async def test_another_scheduler_that_saw_a_part_starts_it_no_second_time(o: Org) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    ticket = await _happens(chart)
    await chart.event(ticket, "created", at=dt.datetime.now(dt.UTC))
    await match(o.tenant)
    first, second = sorted(one.id for one in await _hits(o))
    whose = o.tenant, uuid.UUID(made["id"]), o.people["adam"], ticket
    for hits in ([first, second], [second], [first, second]):
        await starting._start(*whose, hits)
    assert len(await _runs(o)) == 1


async def test_what_happened_first_comes_first(o: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(starting, "MOST_AN_HOUR", 1)
    chart = await _chart(o)
    await _made(o, o.nora)
    tickets = [await _happens(chart, name) for name in ("T1", "T2")]
    await match(o.tenant)
    async with o.db() as db:
        event = m.WorldEvent
        await db.execute(
            update(event)
            .where(event.ref_id == tickets[1])
            .values(stored_at=event.stored_at - dt.timedelta(minutes=1))
        )
    await telling.tick(o.tenant)
    assert await _things(o) == [str(tickets[1])]


async def test_a_paused_agent_is_not_started_and_catches_nothing_up(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _change(o, m.Agent, o.nora.id, pause_reason="manual")
    await _happens(chart)
    await _looks(o)
    await _change(o, m.Agent, o.nora.id, pause_reason=None)
    await telling.tick(o.tenant)
    assert await _runs(o) == [] and await _hits(o) == []
    assert [one["state"] for one in await _mine(o)] == ["on"]


@pytest.mark.parametrize("lost", ["the right", "the agent", "the watch"])
async def test_what_ends_after_it_was_judged_starts_nothing(
    o: Org, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    await _happens(chart)
    await match(o.tenant)
    real = starting._start

    async def later(*asked: Any) -> None:
        if lost == "the right":
            await _is(o, "adam", "viewer")
        elif lost == "the agent":
            await _change(o, m.Agent, o.nora.id, pause_reason="manual")
        else:
            await _change(o, m.Trigger, uuid.UUID(made["id"]), enabled=False)
        await real(*asked)

    monkeypatch.setattr(starting, "_start", later)
    await telling.tick(o.tenant)
    assert await _runs(o) == [] and await _hits(o) == []


async def _signs_in_by_hand(o: Org, agent: m.Agent, *, as_fallback: bool = False) -> None:
    """The agent's model gets a personal subscription."""
    async with o.db() as db:
        login = m.Credential(
            tenant_id=o.tenant,
            name="personal",
            credential_type=SUBSCRIPTION_CREDENTIAL_TYPE,
        )
        db.add(login)
        await db.flush()
        of = {"tenant_id": o.tenant, "provider": "openai_chatgpt", "model": "gpt-5"}
        model = m.ModelConfig(credential_id=login.id, **of)
        db.add(model)
        await db.flush()
        if as_fallback:
            model = m.ModelConfig(fallbacks=["junk", str(model.id)], **of)
            db.add(model)
            await db.flush()
        (await db.get_one(m.Agent, agent.id)).model_config_id = model.id


@pytest.mark.parametrize("as_fallback", [False, True])
async def test_a_model_for_what_a_person_starts_lets_it_rest(o: Org, as_fallback: bool) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _signs_in_by_hand(o, o.nora, as_fallback=as_fallback)
    await _happens(chart)
    await _looks(o)
    assert await _runs(o) == [] and await _hits(o) == []
    assert [one["agentRests"] for one in await _mine(o)] == ["only_by_hand"]
    listed = (await o.get("adam", "/agents/startable")).json()
    assert {one["name"]: one["byWatch"] for one in listed} == {"Nora": False, "Finn": True}
    body = {"listKind": "ticket", "events": [NEW], "agentId": str(o.nora.id), "task": TASK}
    refused = await o.post("adam", "/world/watches", body, status=422)
    assert refused.json() == {"detail": {"code": "agent_not_by_itself"}}


async def test_an_agent_whose_hire_is_not_approved_is_not_started(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _change(o, m.Agent, o.nora.id, status="pending_approval")
    await _happens(chart)
    await _looks(o)
    assert await _runs(o) == [] and await _hits(o) == []
    assert [one["agentRests"] for one in await _mine(o)] == ["not_allowed"]


async def test_its_owner_sees_that_the_agent_is_paused(o: Org) -> None:
    await _chart(o)
    assert (await _made(o, o.nora))["agentRests"] is None
    await _change(o, m.Agent, o.nora.id, pause_reason="manual")
    assert [one["agentRests"] for one in await _mine(o)] == ["paused"]
    # Whoever may not start it is not told how it is.
    await _is(o, "adam", "operator")
    assert [one["agentRests"] for one in await _mine(o)] == ["not_allowed"]


@pytest.mark.parametrize("has_seat", [True, False])
async def test_who_may_not_start_the_agent_learns_no_more_of_it(o: Org, has_seat: bool) -> None:
    """Not whether it sees the entry, and what it is called now only where the list of the
    agents says it too."""
    await _chart(o, "contacts", "sales")
    order = {"kind": "order", "what": "created"}
    made = await _made(o, o.finn, listKind="order", events=[order])
    assert made["agentFinds"] is False
    await has_role(o, "adam", "world:view", "agent:view")
    if has_seat:
        async with o.db() as db:
            seat = {"member_id": o.people["adam"], "department_id": o.finance}
            db.add(m.OrgMemberDepartment(tenant_id=o.tenant, seat_role="dept_viewer", **seat))
    await _change(o, m.Agent, o.finn.id, name="Finn II")
    [one] = await _mine(o)
    assert (one["agentRests"], one["agentFinds"]) == ("not_allowed", None)
    listed = [agent["name"] for agent in (await o.get("adam", "/agents")).json()["items"]]
    assert ("Finn II" in listed) is has_seat
    assert one["agent"] == {"id": str(o.finn.id), "name": "Finn II" if has_seat else None}


async def test_a_deleted_agent_ends_it(o: Org) -> None:
    chart = await _chart(o)
    await _made(o, o.nora)
    await _run_of(o, o.nora)
    await _happens(chart)
    await match(o.tenant)
    await o.call("adam", "DELETE", f"/agents/{o.nora.id}")
    await telling.tick(o.tenant)
    assert not [run for run in await _runs(o) if run.source == "event"]
    assert [(one["state"], one["agentRests"]) for one in await _mine(o)] == [("ended", None)]


@pytest.mark.parametrize(
    "lost", ["the role", "its triggers", "all but the token", "the organisation"]
)
async def test_a_creator_who_may_not_start_nothing(o: Org, lost: str) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    adam = o.people["adam"]
    async with o.db() as db:
        if lost in ("the role", "its triggers"):
            name = "viewer" if lost == "the role" else "operator"
            role = m.Role(tenant_id=o.tenant, name=name, builtin=True, kind="human")
            db.add(role)
            await db.flush()
            (await db.get_one(m.OrgMember, adam)).role_id = role.id
        elif lost == "all but the token":
            # That they had it when they last signed in does not start an agent.
            (await db.get_one(m.OrgMember, adam)).role_id = None
        else:
            await offboard_member(db, tenant_id=o.tenant, member_id=adam)
            (await db.get_one(m.OrgMember, adam)).deleted_at = dt.datetime.now(dt.UTC)
            await db.flush()
            # Also before that took their watches with it.
            assert await why_not(db, adam, o.nora) == "not_allowed"
    await _happens(chart)
    await _looks(o)
    assert await _runs(o) == [] and await _hits(o) == [] and await _notices(o) == []
    async with o.db() as db:
        there = await db.get(m.Trigger, uuid.UUID(made["id"]))
    assert (there is None) == (lost == "the organisation")
    if there is not None:
        assert [one["agentRests"] for one in await _mine(o)] == ["not_allowed"]
    if lost == "its triggers":
        # What came meanwhile is not caught up.
        await _is(o, "adam", "org_admin")
        await telling.tick(o.tenant)
        assert await _runs(o) == []
        assert [one["agentRests"] for one in await _mine(o)] == [None]


# ------------------------------------------------------------ an agent of the maker's own


async def _with_the_system(o: Org, who: str) -> m.Agent:
    """Their own agent, which may use Odoo."""
    pia = await _own_agent(o, who)
    policy = {"enabled": True, "read": True, "modify": True}
    frame = {"closed": True, "tools": {"odoo": policy}}
    await _change(o, m.Department, pia.department_id, frame=frame)
    return pia


def _looks_up(ref: uuid.UUID) -> list[Any]:
    return [("world_look", {"ref": str(ref)})]


async def _bens(o: Org) -> tuple[Map, m.Agent, dict[str, Any]]:
    chart = await _chart(o)
    pia = await _with_the_system(o, "ben")
    await _is(o, "ben", "operator")
    o.roles["ben"] = "operator"
    return chart, pia, await _made(o, pia, "ben")


async def test_an_agent_of_ones_own_sees_what_its_owner_sees(o: Org) -> None:
    chart, pia, made = await _bens(o)
    assert (made["agentFinds"], made["agentRests"]) == (True, None)
    ticket = await _happens(chart, "Roof leaks")
    order = await chart.ref("S1", "sale.order", is_open=True)
    await chart.link(order, ticket, "concerns")
    o.model.will(pia.id, _looks_up(ticket))
    await _looks(o)
    await o.work()
    [run] = await _runs(o)
    assert (run.agent_id, run.context[THING_KEY]) == (pia.id, str(ticket))
    first, second = [sent_text(one) for one in o.model.requests]
    assert "Roof leaks" in first and second.count("Roof leaks") > first.count("Roof leaks")
    # Sales has the tickets and not the orders.
    assert "S1" not in second
    offered = {tool.name for tool in o.model.requests[0].tools}
    assert "world_look" in offered
    # It is nobody's word all the same: no notes for others, nothing of what is theirs alone.
    assert not offered & {"world_note", "world_watch", "own_find", "colleague_find"}
    assert run.context["asker"]["kind"] == "automatic"
    assert is_unasked(run.context) and await _notices(o) == []
    async with o.db() as db:
        assert (await resolve_acting_person(db, run)).member_id is None
        assert await resolve_asker(db, run) == AUTOMATIC


async def test_nor_does_an_agent_of_ones_own_see_what_only_the_login_shows(o: Org) -> None:
    chart, pia, _ = await _bens(o)
    await o.login("ben@odoo", o.people["ben"])
    ticket = await _happens(chart)
    order = await chart.ref("S1", "sale.order", is_open=True)
    await chart.link(order, ticket, "concerns")
    bridge = await chart.shows("ben@odoo", ticket, order)
    o.model.will(pia.id, _looks_up(ticket), _looks_up(order))
    await _looks(o)
    await o.work()
    assert len(await _runs(o)) == 1
    assert "S1" not in sent_text(o.model.requests[-1])
    async with o.db() as db:
        await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "support"))
    await _happens(chart, "T2")
    await _looks(o)
    assert len(await _runs(o)) == 1 and bridge.calls == []


async def test_a_schedule_of_an_agent_of_ones_own_sees_no_map(o: Org) -> None:
    """As before: only what a watch of its owner's started does."""
    chart, pia, _ = await _bens(o)
    ticket = await _happens(chart, "Roof leaks")
    async with o.db() as db:
        of = {"kind": "cron", "cron_expression": "0 5 * * *", "timezone": "UTC", "task_text": TASK}
        by = {"tenant_id": o.tenant, "created_by_member_id": o.people["ben"]}
        cron = m.Trigger(agent_id=pia.id, **of, **by)
        db.add(cron)
        await db.flush()
        assert await fire_trigger(db, cron, tenant_id=o.tenant)
    o.model.will(pia.id, _looks_up(ticket))
    await o.work()
    assert not {t.name for t in o.model.requests[0].tools} & {"world_look", "world_find"}
    assert "Roof leaks" not in sent_text(o.model.requests[-1])


@pytest.mark.parametrize(
    "lost", ["the right", "the owner", "the watch", "the agent", "the release", "its beginning"]
)
async def test_the_owners_sight_is_asked_for_again_in_the_run(o: Org, lost: str) -> None:
    chart, pia, made = await _bens(o)
    ticket = await _happens(chart, "Roof leaks")
    await _looks(o)
    [run] = await _runs(o)
    if lost == "the right":
        await _is(o, "ben", "viewer")
    elif lost == "the owner":
        await _change(o, m.OrgMember, o.people["ben"], deleted_at=func.now())
    elif lost == "the watch":
        await o.call("ben", "DELETE", f"/world/watches/{made['id']}")
    elif lost == "the agent":
        own = await _own_agent(o, "anna")
        await _change(o, m.Agent, pia.id, department_id=own.department_id)
    elif lost == "the release":
        async with o.db() as db:
            await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "support"))
    else:
        # What a run says of its trigger is a copy: the server kept what began it.
        await _change(o, m.AgentRun, run.id, idempotency_key=f"world:{uuid.uuid4()}:x")
    o.model.will(pia.id, _looks_up(ticket))
    await o.work()
    assert o.model.requests or lost == "the owner"
    assert not any("Roof leaks" in sent_text(one) for one in o.model.requests)


@pytest.mark.parametrize("source", ["delegation", "event", "decision"])
async def test_what_it_hands_on_sees_no_more_than_before(o: Org, source: str) -> None:
    """Not even another agent of the same owner."""
    chart, pia, _ = await _bens(o)
    async with o.db() as db:
        team = (await db.get_one(m.Agent, pia.id)).department_id
    other = await o.agent("Ole", team)
    await _happens(chart, "Roof leaks")
    await _looks(o)
    [run] = await _runs(o)
    link = {"parent_run_id": str(run.id)} if source != "event" else {}
    context = {**run.context, **link}
    # Not even if it said that the watch began it. Nor what Pia does after a decision.
    for by in [other] if source == "event" else [other, pia]:
        key = f"{run.idempotency_key}{by.id}"
        of = {"source": source, "context": context, "idempotency_key": key}
        handed = await _run_of(o, by, "queued", **of)
        async with o.db() as db:
            row, agent = await db.get_one(m.AgentRun, handed), await db.get_one(m.Agent, by.id)
            assert not await world_tools_for(db, run=row, agent=agent)
            assert await sight_of_run(db, row, agent, AUTOMATIC) == AUTOMATIC


async def test_a_query_of_such_a_run_is_said_to_be_nobodys(o: Org) -> None:
    chart, pia, _ = await _bens(o)
    await _happens(chart, "Roof leaks")
    await _looks(o)
    [run] = await _runs(o)
    async with o.db() as db:
        asks = SimpleNamespace(
            source=SimpleNamespace(tenant_id=o.tenant),
            caller=SimpleNamespace(agent=pia, conn=o.odoo),
            login=SimpleNamespace(owner_member_id=None),
        )
        query: Any = SimpleNamespace(tool="search_records", key="orders")
        row = await db.get_one(m.AgentRun, run.id)
        await ways._note(db, o.people["ben"], cast(Any, asks), query, row, "ok")
    async with o.db() as db:
        said = await db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == "world.query"))
        assert said is not None and said.actor_id == pia.id
        assert "on_behalf_of" not in said.resource and "ben@" not in str(said.responsible_id)


async def test_such_a_run_takes_no_place_of_its_owner(
    o: Org, monkeypatch: pytest.MonkeyPatch
) -> None:
    chart, pia, _ = await _bens(o)
    asked: list[tuple[Any, Any]] = []
    real = asking.question_place

    def noted(sight: Any, *, agent_id: Any, **more: Any) -> Any:
        asked.append((sight.member_id, agent_id))
        return real(sight, agent_id=agent_id, **more)

    monkeypatch.setattr(asking, "question_place", noted)
    await _happens(chart, "Roof leaks")
    await _looks(o)
    await o.work()
    assert (None, pia.id) in asked and o.people["ben"] not in {who for who, _ in asked}


def _writes(record: int, tool: str = "update_record") -> list[Any]:
    call = {"model": "helpdesk.ticket", "record_id": record, "values": {"stage_id": 2}}
    return [(tool, call)]


async def _number(o: Org, ref: uuid.UUID) -> int:
    async with o.db() as db:
        return int((await db.get_one(m.WorldRef, ref)).record_id)


async def _watches_changes(o: Org) -> tuple[Map, m.Agent, uuid.UUID, dict[str, Any]]:
    """Ben's own agent is started at each change of a ticket, and one was changed."""
    chart = await _chart(o)
    pia = await _with_the_system(o, "ben")
    await _is(o, "ben", "operator")
    o.roles["ben"] = "operator"
    made = await _made(o, pia, "ben", events=[CHANGED])
    ticket = await chart.ref("T1", "helpdesk.ticket", is_open=True)
    return chart, pia, ticket, made


async def _pia_works(o: Org, chart: Map, ticket: uuid.UUID, *turns: Any) -> None:
    """She is started, and does this; her changes are told by the system afterwards."""
    before = len(await _runs(o))
    await _changes(chart, ticket, minutes=2)
    await _looks(o)
    assert len(await _runs(o)) == before + 1
    calls = len(o.source.calls)
    await o.work()
    assert len(o.source.calls) == calls + len(turns)
    assert await _touches(o) == [], "nobody else is told"


@pytest.mark.parametrize("watches", [1, 2])
async def test_the_change_of_an_agent_of_ones_own_does_not_start_it(o: Org, watches: int) -> None:
    chart, pia, ticket, _ = await _watches_changes(o)
    o.model.will(pia.id, _writes(await _number(o, ticket)))
    await _pia_works(o, chart, ticket, 1)
    if watches == 2:
        await _made(o, pia, "ben", events=[CHANGED])
    await _changes(chart, ticket)
    await _looks(o)
    assert len(await _runs(o)) == 1
    assert all(hit.told_at is not None for hit in await _hits(o)), "none waits"
    # Neither the next one of a person much later, nor one at another entry, is hers.
    await _changes(chart, ticket, minutes=-6)
    other = await chart.ref("T2", "helpdesk.ticket", is_open=True)
    await _changes(chart, other)
    await _looks(o)
    assert len(await _runs(o)) == 1 + 2 * watches


async def test_whatever_happens_where_it_works_counts_as_its_doing(o: Org) -> None:
    """Also what its calls do not say. Of another entry only they do."""
    chart, _, ticket, _ = await _watches_changes(o)
    await _pia_works(o, chart, ticket)
    other = await chart.ref("T2", "helpdesk.ticket", is_open=True)
    for one in (ticket, other):
        await _changes(chart, one)
    await _looks(o)
    assert await _things(o) == [str(ticket), str(other)]


async def test_nor_does_its_change_of_another_entry(o: Org) -> None:
    chart, pia, ticket, _ = await _watches_changes(o)
    other = await chart.ref("T2", "helpdesk.ticket", is_open=True)
    o.model.will(pia.id, _writes(await _number(o, other)))
    await _pia_works(o, chart, ticket, 1)
    await _changes(chart, other)
    await _looks(o)
    assert await _things(o) == [str(ticket)]


async def test_nor_what_it_had_another_of_them_do(o: Org) -> None:
    chart, pia, ticket, _ = await _watches_changes(o)
    async with o.db() as db:
        team = (await db.get_one(m.Agent, pia.id)).department_id
    ole = await o.agent("Ole", team)
    await o.leads(pia)
    other = await chart.ref("T2", "helpdesk.ticket", is_open=True)
    task = {"agent_id": str(ole.id), "task_text": "Close the other one."}
    o.model.will(pia.id, [("delegate_task", task)])
    o.model.will(ole.id, _writes(await _number(o, other)))
    await _pia_works(o, chart, ticket, 1)
    await _changes(chart, other)
    await _looks(o)
    assert await _things(o) == [str(ticket)]


async def test_what_a_colleagues_own_agent_changed_starts_mine(o: Org) -> None:
    """Else the absence of a start would tell that a watch had it done."""
    chart, pia, ticket, _ = await _watches_changes(o)
    o.model.will(pia.id, _writes(await _number(o, ticket)))
    await _pia_works(o, chart, ticket, 1)
    await _made(o, o.nora, events=[CHANGED])
    await _changes(chart, ticket)
    await _looks(o)
    assert [run.agent_id for run in await _runs(o)] == [pia.id, o.nora.id]


async def test_two_watches_at_one_event_both_start_the_agent(o: Org) -> None:
    """What was there before it began is not its doing."""
    chart, pia, ticket, _ = await _watches_changes(o)
    await _made(o, pia, "ben", events=[CHANGED])
    await _changes(chart, ticket)
    await _looks(o)
    assert await _things(o) == [str(ticket)] * 2


async def test_what_happens_while_it_waits_for_its_owner_is_not_its_doing(o: Org) -> None:
    """For days, maybe: it does nothing then."""
    chart, _, ticket, _ = await _watches_changes(o)
    await _pia_works(o, chart, ticket)
    [run] = await _runs(o)
    ago = func.now() - dt.timedelta(minutes=30)
    await _change(o, m.AgentRun, run.id, state="waiting_for_approval", created_at=ago)
    async with o.db() as db:
        late = m.RunStateTransition.at - dt.timedelta(minutes=29)
        await db.execute(update(m.RunStateTransition).values(at=late))
    await _changes(chart, ticket)
    await _looks(o)
    assert len(await _runs(o)) == 2


async def _moved_back(o: Org, run: uuid.UUID, began: int, ended: int) -> None:
    """The run was one leg, and one transaction, as without isolation: `updated_at` and the
    times of its calls are those of its beginning. Both in minutes from now."""
    now = dt.datetime.now(dt.UTC)
    first, last = (now - dt.timedelta(minutes=ago) for ago in (began, ended))
    await _change(o, m.AgentRun, run, created_at=first, updated_at=first)
    async with o.db() as db:
        row = await db.get_one(m.AgentRun, run)
        of = m.ToolInvocation.task_id == row.task_id
        await db.execute(update(m.ToolInvocation).where(of).values(created_at=first))
        # The login is older than all of it.
        await db.execute(update(m.Credential).values(updated_at=first - dt.timedelta(days=1)))
        change = m.RunStateTransition
        await db.execute(update(change).where(change.run_id == run).values(at=last))


@pytest.mark.parametrize("same", [True, False])
async def test_what_it_changed_late_in_a_long_run_is_its_doing(o: Org, same: bool) -> None:
    chart, pia, ticket, _ = await _watches_changes(o)
    other = ticket if same else await chart.ref("T2", "helpdesk.ticket", is_open=True)
    o.model.will(pia.id, _writes(await _number(o, other)))
    await _pia_works(o, chart, ticket, 1)
    [run] = await _runs(o)
    await _moved_back(o, run.id, began=200, ended=20)
    await _changes(chart, other, minutes=21)
    await _looks(o)
    assert len(await _runs(o)) == 1
    # Long after it ended it did nothing any more.
    await _changes(chart, other, minutes=10)
    await _looks(o)
    assert len(await _runs(o)) == 2


async def test_a_run_that_goes_on_after_days_is_still_at_work(o: Org) -> None:
    """Its owner answered at last. It is not looked for by when it was last written to."""
    chart, _, ticket, _ = await _watches_changes(o)
    await _pia_works(o, chart, ticket)
    [run] = await _runs(o)
    await _moved_back(o, run.id, began=5000, ended=4000)
    await _changes(chart, ticket)
    await match(o.tenant)
    long_ago = dt.datetime.now(dt.UTC) - dt.timedelta(days=3)
    for state, is_its_doing in (("running", True), ("waiting_for_input", False)):
        await _change(o, m.AgentRun, run.id, state=state, updated_at=long_ago)
        assert await _is_its_doing(o, run) is is_its_doing


async def _that_waits(db: Any, member_id: uuid.UUID) -> starting._Waiting:
    hit, event = m.WorldWatchHit, m.WorldEvent
    await bind_member(db, member_id)
    rows = select(hit.id, event.id, event.stored_at, hit.created_at)
    waits = rows.join(event, event.id == hit.event_id).where(hit.told_at.is_(None))
    one = starting._Waiting(*(await db.execute(waits)).one())
    await bind_member(db, None)
    return one


async def _is_its_doing(o: Org, run: m.AgentRun) -> bool:
    ben = o.people["ben"]
    async with o.db() as db:
        return await starting._is_of_a_start(db, await _that_waits(db, ben), run.agent_id, ben)


async def test_the_runs_of_the_past_are_not_gone_through(o: Org) -> None:
    chart, pia, ticket, made = await _watches_changes(o)
    await _pia_works(o, chart, ticket)
    [run] = await _runs(o)
    past = dt.datetime.now(dt.UTC) - dt.timedelta(days=3)
    async with o.db() as db:
        for n in range(60):
            of = {"tenant_id": o.tenant, "agent_id": pia.id, "source": "event", "state": "done"}
            key, at = f"world:{made['id']}:{n}", {"created_at": past, "updated_at": past}
            old = m.AgentRun(id=uuid.uuid4(), context=run.context, idempotency_key=key, **of, **at)
            db.add(old)
            await db.flush()
            to = {"run_id": old.id, "from_state": "running", "to_state": "done"}
            db.add(m.RunStateTransition(id=uuid.uuid4(), tenant_id=o.tenant, at=past, **to))
    await _changes(chart, ticket, minutes=-30)
    await match(o.tenant)
    async with o.db() as db:
        ben = o.people["ben"]
        one = await _that_waits(db, ben)
        assert not await starting._is_of_a_start(db, one, pia.id, ben)
        assert not await own_runs_behind(db, one.event_id, ben)
        # Each look at how one of them ended is a scan of an index.
        scans = "SELECT sum(pg_stat_get_xact_numscans(indexrelid)) FROM pg_index"
        of = "WHERE indrelid = 'run_state_transition'::regclass"
        assert await db.scalar(text(f"{scans} {of}")) <= 4


async def test_once_somebody_else_wrote_into_it_the_owners_sight_is_gone(o: Org) -> None:
    chart, pia, _ = await _bens(o)
    await _happens(chart)
    await _looks(o)
    [run] = await _runs(o)
    async with o.db() as db:
        row, agent = await db.get_one(m.AgentRun, run.id), await db.get_one(m.Agent, pia.id)
        ben = Asker("person", o.people["ben"])
        assert await sight_of_run(db, row, agent, AUTOMATIC) == ben
        for asker in (Asker("person", o.people["anna"]), UNIDENTIFIED):
            assert await sight_of_run(db, row, agent, asker) == asker


async def test_who_reads_what_an_agent_of_ones_own_did(o: Org) -> None:
    """Its owner alone, not an administrator; and nobody once they left."""
    chart, _, _ = await _bens(o)
    await _happens(chart, "Roof leaks")
    await _looks(o)
    await o.work()
    [run] = await _runs(o)
    assert "odoo_mcp/primary:support" in entries_of(run.context)
    assert (await o.get("ben", f"/runs/{run.id}")).status_code == 200
    for who in ("adam", "mara"):
        r = await o.client.get(f"/api/v1/runs/{run.id}", headers=o.token(who))
        assert r.status_code in (403, 404)


# ----------------------------------------------------------------------------- making one


async def test_only_whoever_may_start_the_agent_makes_one(o: Org) -> None:
    await _chart(o)
    body = {"listKind": "ticket", "events": [NEW], "task": TASK}
    # Ben may, by his token alone, which nobody has at night.
    for who, agent in (("ben", o.nora.id), ("adam", o.oscar.id), ("adam", uuid.uuid4())):
        refused = await o.post(who, "/world/watches", {**body, "agentId": str(agent)}, status=404)
        assert refused.json() == {"detail": {"code": "agent_not_found"}}
    await _change(o, m.Agent, o.nora.id, pause_reason="manual")
    await o.post("adam", "/world/watches", {**body, "agentId": str(o.nora.id)}, status=404)


async def test_it_takes_what_a_trigger_of_the_agent_takes(o: Org) -> None:
    """And the list the page offers says the same of each."""
    await _chart(o)
    pia = await _own_agent(o, "anna")
    for who, role in (("ben", "operator"), ("mara", "dept_manager"), ("anna", "operator")):
        await _is(o, who, role)
        o.roles[who] = role
    can: set[tuple[str, str]] = set()
    for who in ("adam", "ben", "mara", "anna"):
        listed = (await o.get(who, "/agents/startable")).json()
        offered = {one["name"] for one in listed if one["byWatch"]}
        starts = {one["name"] for one in listed}
        made = set[str]()
        for agent in (o.nora, o.finn, pia):
            cron = {"kind": "cron", "taskText": TASK, "cronExpression": "0 7 * * *"}
            body = {"listKind": "ticket", "events": [NEW], "agentId": str(agent.id), "task": TASK}
            url, head = "/api/v1/world/watches", o.token(who)
            watch = await o.client.post(url, headers=head, json=body)
            url = f"/api/v1/agents/{agent.id}/triggers"
            trigger = await o.client.post(url, headers=head, json=cron)
            assert (watch.status_code == 201) == (
                trigger.status_code == 201 and agent.name in starts
            ), (who, agent.name, watch.text, trigger.text)
            if watch.status_code == 201:
                made.add(agent.name)
            else:
                assert (watch.status_code, watch.json()) == (
                    404,
                    {"detail": {"code": "agent_not_found"}},
                )
        assert offered == made
        can |= {(who, name) for name in made}
    assert {("adam", "Nora"), ("adam", "Finn"), ("mara", "Nora"), ("anna", "Pia")} <= can
    assert not can & {("ben", "Nora"), ("adam", "Pia"), ("anna", "Finn")}


async def test_an_owner_who_may_not_look_at_the_map_by_a_role_here(o: Org) -> None:
    """Their seat lets them set triggers of their own agent. What such a watch rests on is
    the map, so they are not left to think that it goes on."""
    chart = await _chart(o)
    pia = await _own_agent(o, "anna")
    await _is(o, "anna", "operator")
    made = await _made(o, pia, "anna")
    await _change(o, m.OrgMember, o.people["anna"], role_id=None)
    await _happens(chart)
    await _looks(o)
    assert await _runs(o) == [] and await _hits(o) == []
    assert [one["agentRests"] for one in await _mine(o, "anna")] == ["not_allowed"]
    [listed] = [
        one for one in (await o.get("anna", "/agents/startable")).json() if one["name"] == "Pia"
    ]
    assert listed["byWatch"] is False
    body = {"listKind": "ticket", "events": [NEW], "agentId": str(pia.id), "task": TASK}
    await o.post("anna", "/world/watches", body, status=404)
    assert [one["id"] for one in await _mine(o, "anna")] == [made["id"]]


async def test_its_task_and_agent_cannot_be_changed(o: Org) -> None:
    await _chart(o)
    made = await _made(o, o.nora)
    path = f"/world/watches/{made['id']}"
    for body, status in (
        ({"ownLogin": False}, 404),
        ({"ownLogin": False, "task": "Other"}, 422),
        ({"agentId": str(o.finn.id)}, 422),
    ):
        await o.call("adam", "PATCH", path, json=body, status=status)
    assert await _mine(o) == [made]


async def test_its_maker_reads_of_the_run_what_a_trigger_would_show(o: Org) -> None:
    """Also of an agent that sees more than they do."""
    chart = await _chart(o, "contacts", "support")
    await _is(o, "mara", "dept_manager")
    await _made(o, o.nora, "mara")
    await _happens(chart, "Roof leaks")
    await _looks(o)
    ordinary = await o.trigger("event", event_source="core", event_type="other", name=None)
    async with o.db() as db:
        row = await db.get_one(m.Trigger, ordinary.id)
        row.task_text = TASK
        assert await fire_trigger(db, row, tenant_id=o.tenant, idempotency_key="k", cause=AUTOMATIC)
    await o.work()
    by_watch, by_trigger = await _runs(o)
    assert THING_KEY in by_watch.context and THING_KEY not in by_trigger.context
    pages = []
    for run in (by_watch, by_trigger):
        page = (await o.get("mara", f"/runs/{run.id}")).json()
        pages.append({key: value for key, value in page.items() if not _is_own(key)})
    assert pages[0] == pages[1]
    listed = (await o.get("mara", f"/agents/{o.nora.id}/runs")).json()
    rows = listed["items"] if isinstance(listed, dict) else listed
    assert set(rows[0]) == set(rows[1])
    # Whoever may not read its runs does not get to by having made the watch.
    await _is(o, "mara", "member")
    o.roles["mara"] = "member"
    for run in (by_watch, by_trigger):
        await o.get("mara", f"/runs/{run.id}", status=403)


def _is_own(key: str) -> bool:
    """What two runs never have in common."""
    return (
        key == "id" or key.endswith("At") or key in ("durationMs", "steps", "stepTimings", "taskId")
    )


async def test_it_counts_among_the_watches(o: Org, monkeypatch: pytest.MonkeyPatch) -> None:
    await _chart(o)
    monkeypatch.setattr(store, "MOST_WATCHES", 2)
    await _made(o, o.nora)
    plain = {"listKind": "ticket", "events": [NEW]}
    await o.post("adam", "/world/watches", plain)
    for more in ({}, {"agentId": str(o.nora.id), "task": TASK}):
        refused = await o.post("adam", "/world/watches", {**plain, **more}, status=409)
        assert refused.json() == {"detail": {"code": "too_many_watches"}}


async def test_not_out_of_a_chat_with_private_words(o: Org) -> None:
    """Its department reads the task."""
    await _chart(o)
    await _made(o, o.nora)
    async with o.db() as db:
        trigger = await db.scalar(select(m.Trigger))
        assert trigger is not None
        on = store.watch_of(trigger)
    private = await _run_of(o, o.oscar, source="chat")
    async with o.db() as db:
        run = await db.get_one(m.AgentRun, private)
        with pytest.raises(store.PrivateWords):
            await store.add_starting(
                db,
                on,
                None,
                tenant_id=o.tenant,
                member_id=o.people["adam"],
                name=None,
                agent=await db.get_one(m.Agent, o.nora.id),
                task=TASK,
                made_in=run,
            )


async def test_its_creator_ends_it_and_nobody_else(o: Org) -> None:
    chart = await _chart(o)
    made = await _made(o, o.nora)
    await _happens(chart)
    await match(o.tenant)
    assert await _mine(o, "mara") == []
    await o.call("mara", "DELETE", f"/world/watches/{made['id']}", status=404)
    await o.call("adam", "DELETE", f"/world/watches/{made['id']}")
    await telling.tick(o.tenant)
    assert (await _mine(o), await _hits(o), await _runs(o)) == ([], [], [])


async def test_it_is_in_no_list_of_triggers(o: Org) -> None:
    """Nor is it changed there, copied with the agent or exported, nor hinted at."""
    await _chart(o)
    made = await _made(o, o.nora)
    for who in ("adam", "mara"):
        assert (await o.get(who, f"/agents/{o.nora.id}/triggers")).json() == []
        path = f"/triggers/{made['id']}"
        gone = await o.call(who, "DELETE", f"/triggers/{uuid.uuid4()}", status=404)
        for method, more in (("PATCH", {"json": {"taskText": "x"}}), ("DELETE", {})):
            assert (await o.call(who, method, path, status=404, **more)).json() == gone.json()
    async with o.db() as db:
        assert await _triggers_of(db, [o.nora.id]) == {o.nora.id: []}
        assert await also_active_trigger_kinds(db, agent_id=o.nora.id, kind="cron") == []
        said = {"capa_name": "nora_copy", "version": "1.0.0", "summary": "Nora"}
        export = await build_agent_export(db, tenant_id=o.tenant, agent_id=o.nora.id, **said)
        assert TASK not in str(export)
    assert [one["id"] for one in await _mine(o)] == [made["id"]]
