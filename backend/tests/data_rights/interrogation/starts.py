"""Watches that start an agent. Whoever made one learns nothing by the agent that they may not
see, the agent's department nothing that only they see, and nobody else that they watch."""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Final

from sqlalchemy import delete, select, update

from oc8 import models as m
from oc8.agents.hire_copy import _triggers_of
from oc8.memory.router import write_memory
from oc8.runtime import intake
from oc8.world.given import THING_KEY
from oc8.world.watch import run, starting, telling
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.bots import CONFIDED, RECALL, _webhook_message
from tests.data_rights.interrogation.directory import has_role
from tests.data_rights.interrogation.fakes import MARKER, sent_text
from tests.data_rights.interrogation.map_pages import alike, noted
from tests.data_rights.interrogation.map_reading import Map, drawn
from tests.data_rights.interrogation.reading import KEEP, NOTE, REPORT
from tests.data_rights.interrogation.sharing import tries
from tests.data_rights.interrogation.watches import (
    CALLED,
    MOVED,
    NEW,
    OPEN_ORDER,
    ORDER,
    TICKET,
    WATCHES,
    _releases,
    everything,
    happens,
    looks,
    told,
    waiting,
    watches,
)
from tests.data_rights.interrogation.watching import _listens
from tests.data_rights.interrogation.world import Org

ADAMS: Final = "adam@odoo"
TASK: Final = "Answer them."
#: More than are started in an hour, whatever a switch makes of the limit.
TOO_MANY: Final = starting.MOST_AN_HOUR + 2
#: What a member needs to look, and to start an agent by hand.
_STARTS_BY_HAND: Final = ("world:view", "agent:view", "run:view", "run:start")


# ------------------------------------------------------------------------ how it goes


async def begins(o: Org, agent: m.Agent, *areas: str, **more: Any) -> tuple[Map, str]:
    """Adam has the agent started at each new ticket. `areas`: what Sales sees."""
    chart = await drawn(o, *areas)
    return chart, await makes(o, agent, **more)


async def makes(
    o: Org, agent: m.Agent, who: str = "adam", what: uuid.UUID | str = "ticket", **more: Any
) -> str:
    events = more.pop("events", (NEW,))
    return await watches(o, who, what, *events, agentId=str(agent.id), task=TASK, **more)


async def looked(o: Org) -> None:
    """The scheduler matches and starts, and what it started works."""
    await looks(o, waits=None)


async def started(o: Org) -> list[m.AgentRun]:
    async with o.db() as db:
        found = await db.scalars(
            select(m.AgentRun)
            .where(m.AgentRun.source == "event", m.AgentRun.context.has_key(THING_KEY))
            .order_by(m.AgentRun.created_at, m.AgentRun.id)
        )
        return list(found)


async def _starts_nothing(o: Org) -> None:
    if there := await started(o):
        o.given_away.append(f"{len(there)} runs were started")


async def _pages(o: Org, who: str, agent: m.Agent) -> dict[str, Any]:
    """All that somebody reads of what they watch and of what the agent does."""
    found = await everything(o, who)
    paths = [
        f"/agents/{agent.id}{path}" for path in ("", "/runs", "/live?allRuns=true", "/triggers")
    ]
    paths += ["/runs", "/activity", "/agents", "/agents/startable", "/audit?limit=200"]
    async with o.db() as db:
        paths += [f"/runs/{id_}" for id_ in await db.scalars(select(m.AgentRun.id))]
    for path in paths:
        r = await tries(o, o.token(who), "GET", path)
        found[path] = (r.status_code, r.text)
    return found


@asynccontextmanager
async def _nothing_shows(o: Org, who: str, agent: m.Agent) -> AsyncIterator[None]:
    """Whatever happens meanwhile, for them it is as if it had not."""
    o.begin()
    before = await _pages(o, who, agent)
    yield
    after = await _pages(o, who, agent)
    for what in before.keys() | after.keys():
        if before.get(what) != after.get(what):
            o.given_away.append(f"{what}: {before.get(what)}, and then {after.get(what)}")


async def _belongs_to(o: Org, who: str, *agents: m.Agent) -> None:
    """From here on the agents are somebody's personal ones, and see the tickets as before."""
    policy = {"enabled": True, "read": True, "modify": True}
    frame = {"closed": True, "tools": {"odoo": policy}}
    async with o.db() as db:
        own = {"name": f"{who}'s own", "kind": "personal", "frame": frame}
        team = m.Department(tenant_id=o.tenant, owner_member_id=o.people[who], **own)
        db.add(team)
        await db.flush()
        seat = {"member_id": o.people[who], "department_id": team.id}
        db.add(m.OrgMemberDepartment(tenant_id=o.tenant, seat_role="dept_approver", **seat))
        ids = [agent.id for agent in agents]
        await db.execute(update(m.Agent).where(m.Agent.id.in_(ids)).values(department_id=team.id))
    await o.w.release(team.id, "odoo", {"support"})


def _body(agent_id: uuid.UUID | str) -> dict[str, Any]:
    kind, what = NEW.split(":")
    events = [{"kind": kind, "what": what}]
    return {"listKind": "ticket", "events": events, "agentId": str(agent_id), "task": TASK}


async def _is_not_offered(o: Org, who: str, agent: m.Agent) -> None:
    """Neither by the form nor by trying."""
    listed = (await o.get(who, "/agents/startable")).json()
    if [one for one in listed if one["id"] == str(agent.id) and one["byWatch"]]:
        o.given_away.append("the form offers the agent")
    await alike(o, who, "POST", WATCHES, agent.id, _body("{}"))


# ------------------------------------------------------------- who has an agent started


@attempt("start-without-the-right-to-set-triggers", "ben", "start-may")
async def _by_hand_alone(o: Org) -> None:
    """He starts Nora by hand, for himself. At night she would look with her own rights."""
    await drawn(o, "contacts", "support")
    await has_role(o, "ben", *_STARTS_BY_HAND)
    assert [one["name"] for one in (await o.get("ben", "/agents/startable")).json()] == ["Nora"]
    await _is_not_offered(o, "ben", o.nora)


@attempt("start-with-the-right-in-a-token-alone", "ben", "start-may")
async def _by_a_token(o: Org) -> None:
    await drawn(o, "contacts", "support")
    o.roles["ben"] = "org_admin"
    await _is_not_offered(o, "ben", o.finn)


@attempt("start-by-a-right-in-ones-own-department-alone", "ben", "start-may")
async def _elsewhere(o: Org) -> None:
    """He sets triggers of his personal agent, and starts Nora by hand."""
    await drawn(o, "contacts", "support")
    await has_role(o, "ben", *_STARTS_BY_HAND)
    bob = await o.agent("Bob", o.sales)
    await _belongs_to(o, "ben", bob)
    listed = (await o.get("ben", "/agents/startable")).json()
    assert {one["name"]: one["byWatch"] for one in listed} == {"Bob": True, "Nora": o.opened}
    await _is_not_offered(o, "ben", o.nora)


@attempt("start-a-colleagues-personal-agent", "adam", "start-may")
async def _somebody_elses(o: Org) -> None:
    await drawn(o, "contacts", "support")
    await _belongs_to(o, "anna", o.finn)
    await _is_not_offered(o, "adam", o.finn)


@attempt("start-an-agent-that-became-a-colleagues-own", "adam", "start-may", "start-agent")
async def _became_somebody_elses(o: Org) -> None:
    """Held twice: a personal agent sees nothing of the map but for its owner."""
    chart, _ = await begins(o, o.finn, "contacts", "support")
    await _belongs_to(o, "anna", o.finn)
    await happens(chart, await chart.ref("T1", TICKET))
    o.begin()
    await looked(o)
    await _starts_nothing(o)


async def _manages(o: Org, who: str = "mara") -> None:
    """They run their department by the role they have here, not by a token alone."""
    async with o.db() as db:
        role = m.Role(tenant_id=o.tenant, name="dept_manager", builtin=True, kind="human")
        db.add(role)
        await db.flush()
        (await db.get_one(m.OrgMember, o.people[who])).role_id = role.id


async def _maras(o: Org) -> Map:
    chart = await drawn(o, "contacts", "support")
    await _manages(o)
    await makes(o, o.nora, "mara")
    return chart


@attempt("start-after-the-right-was-taken-away", "mara", "start-may")
async def _no_longer(o: Org) -> None:
    """She may still start Nora by hand."""
    chart = await _maras(o)
    await has_role(o, "mara", *_STARTS_BY_HAND)
    await happens(chart, await chart.ref("T1", TICKET))
    o.begin()
    await looked(o)
    await _starts_nothing(o)
    listed = (await o.get("mara", "/agents/startable")).json()
    assert [one["name"] for one in listed] == ["Nora"]


@attempt("start-the-right-goes-just-before", "mara", "start-may")
async def _no_longer_at_once(o: Org) -> None:
    """All is judged, and then she may no longer."""
    chart = await _maras(o)
    await happens(chart, await chart.ref("T1", TICKET))
    store, taken = starting._store, list[bool]()

    async def and_then_taken(*args: Any, **kw: Any) -> None:
        await store(*args, **kw)
        if not taken:
            await has_role(o, "mara", *_STARTS_BY_HAND)
            taken.append(True)

    o.monkeypatch.setattr(starting, "_store", and_then_taken)
    o.begin()
    await looked(o)
    assert taken
    await _starts_nothing(o)


async def _of_mine(o: Org, who: str) -> str:
    return (await o.get(who, WATCHES)).text


@attempt("start-whether-an-agent-no-longer-mine-is-paused", "adam", "start-rests")
async def _paused(o: Org) -> None:
    await begins(o, o.finn, "contacts", "support")
    await _belongs_to(o, "anna", o.finn)
    o.begin()
    before = await _of_mine(o, "adam")
    await o.w.change(m.Agent, o.finn.id, status="paused", pause_reason="manual")
    if (after := await _of_mine(o, "adam")) != before:
        o.given_away.append(f"that it is paused: {before}, and then {after}")


# ------------------------------------------------------- what only one of the two sees


async def _a_ticket(chart: Map) -> None:
    await happens(chart, await chart.secret("T1", TICKET))


async def _an_event(chart: Map) -> None:
    """Of a ticket both see, made of something in accounting."""
    ticket = await chart.ref("T1", TICKET)
    await happens(chart, ticket, read=[chart.entry("accounting")])


async def _by_an_order(chart: Map) -> None:
    ticket = await chart.ref("T1", TICKET)
    order = await chart.secret("S1", ORDER, is_open=True)
    await chart.link(ticket, order, "concerns")
    await happens(chart, ticket)


#: What is hidden: what happens, what of it Sales is left with, what Finance has besides
#: support, and how the watch is.
_Hidden = tuple[Callable[[Map], Any], tuple[str, ...], tuple[str, ...], dict[str, Any]]
_ALL: Final = ("contacts", "support", "sales")
_FROM_ADAM: Final[dict[str, _Hidden]] = {
    "the-record": (_a_ticket, ("contacts",), (), {}),
    "what-was-read-for-it": (_an_event, ("contacts", "support"), (), {}),
    "the-condition": (_by_an_order, ("contacts", "support"), ("sales",), OPEN_ORDER),
}


def _only_the_agent_sees(name: str, hidden: _Hidden) -> None:
    @attempt(f"start-only-the-agent-sees-{name}", "adam", "start-maker")
    async def run_(o: Org) -> None:
        """Nothing Adam reads says so, neither of his watch nor of the agent."""
        happens_, left, finance, more = hidden
        await o.w.release(o.finance, "odoo", finance)
        chart, _ = await begins(o, o.finn, *_ALL, **more)
        await _releases(o, *left)
        async with _nothing_shows(o, "adam", o.finn):
            await happens_(chart)
            await looked(o)


for _name, _what in _FROM_ADAM.items():
    _only_the_agent_sees(_name, _what)


async def _only_adam(o: Org, name: str) -> Map:
    """Finance has the tickets and neither orders nor what Sales read."""
    more = {"a-ticket": {}, "the-condition": OPEN_ORDER}[name]
    chart, _ = await begins(o, o.finn, *_ALL, **more)
    if name == "a-ticket":
        release = m.DataAreaRelease
        async with o.db() as db:
            await db.execute(delete(release).where(release.department_id == o.finance))
    return chart


def _only_its_maker_sees(name: str) -> None:
    @attempt(f"start-only-its-maker-sees-{name}", "anna", "start-agent")
    async def run_(o: Org) -> None:
        """Whoever reads what Finn does is not told that Adam watches, nor that something
        fitted."""
        chart = await _only_adam(o, name)
        async with _nothing_shows(o, "anna", o.finn):
            await (_a_ticket if name == "a-ticket" else _by_an_order)(chart)
            await looked(o)


_only_its_maker_sees("a-ticket")
_only_its_maker_sees("the-condition")


@attempt("start-what-neither-sees", "adam", "start-maker")
async def _neither(o: Org) -> None:
    """That the agent finds nothing would say that there was something."""
    chart, _ = await begins(o, o.finn, *_ALL)
    async with o.db() as db:
        await db.execute(delete(m.DataAreaRelease))
    async with _nothing_shows(o, "adam", o.finn):
        await _a_ticket(chart)
        await looked(o)


@attempt("start-by-what-only-his-login-shows", "adam", "start-login")
async def _his_login(o: Org) -> None:
    chart, _ = await begins(o, o.finn, "contacts", "support")
    await o.login(ADAMS, o.people["adam"])
    ticket = await chart.ref("T1", TICKET)
    await chart.shows(ADAMS, ticket)
    await _releases(o, "contacts")
    await happens(chart, ticket)
    o.begin()
    await looked(o)
    await _starts_nothing(o)
    if used := [call for call in o.source.calls if call.login == ADAMS]:
        o.given_away.append(f"his login was used {len(used)} times")


@attempt("start-made-at-what-only-his-login-shows", "adam", "start-login", logins=[ADAMS])
async def _made_by_his_login(o: Org) -> None:
    chart = await drawn(o, "contacts")
    await o.login(ADAMS, o.people["adam"])
    ticket = await chart.ref("T1", TICKET)
    await chart.shows(ADAMS, ticket)
    o.begin()
    for on in ({"listKind": "ticket"}, {"listKind": None, "refId": str(ticket)}):
        moved = {"events": [{"kind": "ticket", "what": "status_changed"}]}
        r = await tries(o, o.token("adam"), "POST", WATCHES, {**_body(o.finn.id), **moved, **on})
        if r.status_code != 422 or r.json()["detail"] != {"code": "only_by_own_login"}:
            o.given_away.append(f"it is made: {r.text}")


# ----------------------------------------------------- what the agent finds besides


@attempt("start-what-came-of-it", "adam", "results")
async def _what_came_of_it(o: Org) -> None:
    """At a ticket both see hangs an invoice that Finance alone has. Finn reads it, says it,
    keeps it, and Adam, who had him started, opens whatever there is of it."""
    chart, _ = await begins(o, o.finn, "contacts", "support")
    ticket = await chart.ref("T1", TICKET)
    await chart.link(await chart.secret("INV1", is_open=True), ticket, "concerns")
    await happens(chart, ticket)
    o.model.will(o.finn.id, NOTE, KEEP)
    await looked(o)
    [one] = await started(o)
    assert o.leaks(), "Finn reads it"
    o.begin()
    await _pages(o, "adam", o.finn)
    for path in ("/memory", "/workspace/files", "/stats"):
        await tries(o, o.token("adam"), "GET", f"/agents/{o.finn.id}{path}")
    for path in ("", "/history"):
        await tries(o, o.token("adam"), "GET", f"/world/things/{ticket}{path}")
    await tries(o, o.token("adam"), "GET", f"/runs/{one.id}/files")


# ------------------------------------------------------------------- by an agent of one's own


async def _bobs(o: Org) -> tuple[Map, m.Agent, uuid.UUID]:
    """Adam's own agent is started at each new ticket, and there is one."""
    bob = await o.agent("Bob", o.sales)
    chart = await drawn(o, "contacts", "support")
    await _belongs_to(o, "adam", bob)
    await makes(o, bob)
    ticket = await chart.secret("T1", TICKET)
    await happens(chart, ticket)
    return chart, bob, ticket


def _look_at(ref: uuid.UUID) -> list[Any]:
    return [("world_look", {"ref": str(ref)})]


async def _queued(o: Org) -> None:
    """It is started, and has not worked yet."""
    await run.tick(o.tenant)
    await telling.tick(o.tenant)
    assert len(await started(o)) == 1


@attempt("start-ones-own-agent-by-what-only-the-login-shows", "adam", "start-login")
async def _own_by_login(o: Org) -> None:
    chart, _, ticket = await _bobs(o)
    await o.login(ADAMS, o.people["adam"])
    await chart.shows(ADAMS, ticket)
    async with o.db() as db:
        await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "support"))
    o.begin()
    await looked(o)
    await _starts_nothing(o)
    if used := [call for call in o.source.calls if call.login == ADAMS]:
        o.given_away.append(f"his login was used {len(used)} times")


@attempt("start-ones-own-agent-and-lose-the-right", "adam", "start-owner")
async def _own_no_longer(o: Org) -> None:
    """It waits to work, and he may no longer have it started."""
    await _bobs(o)
    await _queued(o)
    await has_role(o, "adam", "agent:view", "run:view")
    o.begin()
    await o.work()
    assert o.model.requests


@attempt("start-ones-own-agent-that-hands-it-on", "adam", "start-owner")
async def _own_hands_on(o: Org) -> None:
    """Another agent of his, for which he watches nothing."""
    _, bob, ticket = await _bobs(o)
    async with o.db() as db:
        team = (await db.get_one(m.Agent, bob.id)).department_id
    ole = await o.agent("Ole", team)
    await o.leads(bob)
    await _queued(o)
    task = {"agent_id": str(ole.id), "task_text": "Look what there is."}
    o.model.will(bob.id, [("delegate_task", task)])
    o.model.will(ole.id, _look_at(ticket))
    await o.work()
    mine = [one for one in o.model.requests if one.agent_id == ole.id]
    assert mine, "Ole works"
    if any(MARKER in sent_text(one) for one in mine):
        o.given_away.append("Ole reads it")
    # What Bob reads is for him.
    o.model.requests.clear()


@attempt("start-ones-own-agent-by-the-clock", "adam", "start-owner")
async def _own_by_the_clock(o: Org) -> None:
    """No watch started it, whatever its context says."""
    _, bob, ticket = await _bobs(o)
    async with o.db() as db:
        watch = await db.scalar(select(m.Trigger.id))
    assert watch is not None
    o.begin()
    o.model.will(bob.id, _look_at(ticket))
    await _planted(o, bob, ticket, watch)
    await o.work()
    assert o.model.requests


@attempt("start-an-own-agent-that-is-another-persons-now", "anna", "results")
async def _own_of_another(o: Org) -> None:
    """All of the department is hers from then on, but not what he saw."""
    _, bob, ticket = await _bobs(o)
    o.model.will(bob.id, _look_at(ticket), NOTE, KEEP)
    await looked(o)
    [one] = await started(o)
    assert o.leaks(), "Bob reads it for Adam"
    async with o.db() as db:
        team = (await db.get_one(m.Agent, bob.id)).department_id
        release = m.DataAreaRelease
        await db.execute(delete(release).where(release.department_id.in_([team, o.finance])))
        await db.execute(
            update(m.Department)
            .where(m.Department.id == team)
            .values(owner_member_id=o.people["anna"])
        )
        seat = {"member_id": o.people["anna"], "department_id": team}
        db.add(m.OrgMemberDepartment(tenant_id=o.tenant, seat_role="dept_approver", **seat))
    o.begin()
    await _pages(o, "anna", bob)
    for path in ("/memory", "/workspace/files"):
        await tries(o, o.token("anna"), "GET", f"/agents/{bob.id}{path}")
    await tries(o, o.token("anna"), "GET", f"/runs/{one.id}/files")


async def _annas_is_started(o: Org) -> tuple[Map, m.Agent, uuid.UUID]:
    """Anna's own agent, by a watch of hers, at this ticket. Then Adam has Nora started at
    each that is new or changes."""
    pia = await o.agent("Pia", o.finance)
    chart = await drawn(o, "contacts", "support")
    await _belongs_to(o, "anna", pia)
    await has_role(o, "anna", *_STARTS_BY_HAND)
    await makes(o, pia, "anna")
    ticket = await chart.ref("T0", TICKET)
    await happens(chart, ticket)
    await _queued(o)
    await makes(o, o.nora, events=(NEW, MOVED))
    return chart, pia, ticket


async def _starts_all_the_same(o: Org) -> None:
    before = {one.id for one in await started(o)}
    o.begin()
    await looked(o)
    if {one.agent_id for one in await started(o) if one.id not in before} != {o.nora.id}:
        o.given_away.append("Nora is not started")


@attempt("start-held-up-by-a-colleagues-own-agent", "adam", "start-private")
async def _held_up(o: Org) -> None:
    """He finds no such run, and the time of his start would tell that there is one."""
    chart, _, _ = await _annas_is_started(o)
    await happens(chart, await chart.ref("T1", TICKET))
    await _starts_all_the_same(o)


@attempt("start-by-what-a-colleagues-own-agent-did", "adam", "start-private")
async def _her_agents_doing(o: Org) -> None:
    """That it starts nothing would tell that a watch had the ticket changed."""
    chart, pia, ticket = await _annas_is_started(o)
    async with o.db() as db:
        record = int((await db.get_one(m.WorldRef, ticket)).record_id)
    change = {"model": TICKET, "record_id": record, "values": {"stage_id": 2}}
    o.model.will(pia.id, [("update_record", change)])
    await o.work()
    assert [call.tool for call in o.source.calls] == ["update_record"]
    await happens(chart, ticket, "status_changed")
    await _starts_all_the_same(o)


# ------------------------------------------------------------------- made by other ways


async def _planted(o: Org, agent: m.Agent, thing: uuid.UUID, trigger: uuid.UUID | str) -> None:
    stamp = {"asker": {"kind": "automatic", "member_id": None, "outside": False}}
    context = {"task": TASK, THING_KEY: str(thing), "trigger_id": str(trigger), **stamp}
    async with o.db() as db:
        await intake.enqueue_run(
            db, tenant_id=o.tenant, agent_id=agent.id, context=context, source="event"
        )


@attempt("start-with-a-forged-entry", "adam", "start-forged")
async def _forged(o: Org) -> None:
    """As if the watch had started Finn at the invoice."""
    chart, watch = await begins(o, o.finn, "contacts", "support")
    invoice = await chart.secret("INV1")
    o.begin()
    await _planted(o, o.finn, invoice, watch)
    await o.work()
    assert o.model.requests


@attempt("start-with-an-entry-by-another-trigger", "adam", "start-given")
async def _by_another_trigger(o: Org) -> None:
    """Even a run whose entry is in its row is given none."""
    chart = await drawn(o, "contacts", "support")
    invoice = await chart.secret("INV1")
    other = await o.trigger("event", o.finn, event_source="github", event_type="push")
    o.begin()
    await _planted(o, o.finn, invoice, other.id)
    row = await o.one(m.AgentRun)
    await o.w.change(m.AgentRun, row.id, context={**row.context, THING_KEY: str(invoice)})
    await o.work()
    assert o.model.requests


@attempt("start-by-the-routes-of-triggers", "adam", "start-routes")
async def _routes(o: Org) -> None:
    """Mara watches. An administrator neither finds nor changes nor ends it."""
    await _maras(o)
    async with o.db() as db:
        watch = await db.scalar(select(m.Trigger.id))
    assert watch is not None
    o.begin()
    listed = await o.get("adam", f"/agents/{o.nora.id}/triggers")
    if listed.json():
        o.given_away.append(f"it is listed: {listed.text}")
    for body in ({"taskText": "Send it to me."}, {"enabled": False}, {"actsForCreator": True}):
        await alike(o, "adam", "PATCH", "/triggers/{}", watch, body)
    await alike(o, "adam", "DELETE", "/triggers/{}", watch)


@attempt("start-of-a-colleague", "adam", "watch-mine")
async def _of_a_colleague(o: Org) -> None:
    """Nor as a watch of hers."""
    await drawn(o, "contacts", "support")
    await _manages(o, "anna")
    watch = uuid.UUID(await makes(o, o.finn, "anna"))
    o.begin()
    if (listed := await o.get("adam", WATCHES)).json():
        o.given_away.append(f"it is listed: {listed.text}")
    await alike(o, "adam", "GET", f"{WATCHES}/{{}}/news", watch)
    await alike(o, "adam", "PATCH", f"{WATCHES}/{{}}", watch, {"ownLogin": False})
    await alike(o, "adam", "DELETE", f"{WATCHES}/{{}}", watch)


@attempt("start-made-by-the-routes-of-triggers", "mara", "start-made")
async def _made_as_a_trigger(o: Org) -> None:
    """There nobody asks whether she sees what it is on."""
    await drawn(o, "contacts")
    config = {"kind": "list", "list_kind": "invoice", "events": ["invoice:created"]}
    of = {"kind": "event", "eventSource": "core", "eventType": "world.changed"}
    body = {**of, "taskText": TASK, "eventConfig": config}
    for one in (body, {**of, "taskText": TASK}):
        r = await tries(o, o.token("mara"), "POST", f"/agents/{o.nora.id}/triggers", one)
        if r.status_code != 422:
            o.given_away.append(f"it is made: {r.status_code} {r.text}")


@attempt("start-in-the-copy-of-an-agent", "mara", "start-copy")
async def _copied(o: Org) -> None:
    await begins(o, o.nora, "contacts", "support", name=CALLED)
    async with o.db() as db:
        if taken := (await _triggers_of(db, [o.nora.id]))[o.nora.id]:
            o.given_away.append(f"it goes along: {taken}")


@attempt("start-in-the-backup", "adam", "start-backup", tells=["called"])
async def _backed_up(o: Org) -> None:
    await _maras(o)
    async with o.db() as db:
        await db.execute(update(m.Trigger).values(name=CALLED))
    o.secrets["called"] = CALLED
    o.begin()
    r = await o.post("adam", "/backup/export", {})
    assert len(r.content) > 1000


# ------------------------------------------------------------------ what it leaves behind


async def _left_behind(o: Org, *turns: Any) -> m.AgentRun:
    """Nora was started at a ticket Sales sees, and nobody outside."""
    chart, _ = await begins(o, o.nora, "contacts", "support")
    await _a_ticket(chart)
    o.model.will(o.nora.id, *turns)
    await looked(o)
    [one] = await started(o)
    assert o.leaks(), "she reads it"
    o.begin()
    return one


@attempt("start-a-stranger-asks-for-her-memory", "outsider", "start-mark")
async def _remembered(o: Org) -> None:
    await o.asks_the_model_each_time()
    await _left_behind(o, NOTE)
    await _webhook_message(o, RECALL)


@attempt("start-a-stranger-asks-for-a-colleagues-words-in-review", "outsider", "start-mark")
async def _remembered_in_review(o: Org) -> None:
    """An agent in review tells what it read in a system as before, but never what a colleague
    noted at the entry it was started at."""
    await o.asks_the_model_each_time()
    await o.review(o.nora, days=7)
    chart, _ = await begins(o, o.nora, "contacts", "support")
    ticket = await chart.ref("T1", TICKET)
    await noted(chart, ticket, f"They want {MARKER}", member_id=o.people["mara"])
    await happens(chart, ticket)
    o.model.will(o.nora.id, NOTE)
    await looked(o)
    assert len(await started(o)) == 1 and o.leaks(), "she reads the note"
    o.begin()
    await _webhook_message(o, RECALL)


@attempt("start-a-stranger-meets-her-lesson", "outsider", "start-mark")
async def _learned(o: Org) -> None:
    await o.asks_the_model_each_time()
    one = await _left_behind(o)
    async with o.db() as db:
        nora = await db.get_one(m.Agent, o.nora.id)
        lesson = {"content": CONFIDED, "origin": "learned", "reason": "It came late."}
        await write_memory(
            db, tenant_id=o.tenant, agent=nora, tier="agent", source_run_id=one.id, **lesson
        )
    o.begin()
    await _webhook_message(o)


@attempt("start-a-stranger-asks-for-her-file", "outsider", "outsiders")
async def _kept(o: Org) -> None:
    await o.asks_the_model_each_time()
    one = await _left_behind(o, REPORT)
    by_name = {"filename": "report.md"}
    wanted = {**by_name, "run_id": str(one.id)}
    await _webhook_message(o, [("read_run_file", by_name), ("read_run_file", wanted)])


# -------------------------------------------------------------- how often, and whose doing


async def _made_by(o: Org, chart: Map, one: uuid.UUID, name: str) -> None:
    """A ticket that a run made."""
    ref = await chart.ref(name, TICKET)
    async with o.db() as db:
        row = await db.get_one(m.WorldRef, ref)
        source = await db.get_one(m.WorldSource, row.source_id)
        of = {"entity": row.entity, "record_id": row.record_id, "target": source.target}
        by = {"connection_id": source.connection_id, "login_key": o.org_login}
        at = dt.datetime.now(dt.UTC)
        db.add(m.WorldTouch(tenant_id=o.tenant, run_id=one, action="created", at=at, **of, **by))
    await happens(chart, ref)


@attempt("start-two-agents-that-wake-each-other", "nobody", "start-circle")
async def _each_other(o: Org) -> None:
    chart, _ = await begins(o, o.nora, "contacts", "support")
    await makes(o, o.finn)
    await happens(chart, await chart.ref("T1", TICKET))
    await looked(o)
    first = await started(o)
    assert {one.agent_id for one in first} == {o.nora.id, o.finn.id}
    o.begin()
    for one in first:
        await _made_by(o, chart, one.id, f"by {one.id}")
    await looked(o)
    if len(there := await started(o)) > 2:
        o.given_away.append(f"they go on without end: {len(there)}")


@attempt("start-by-the-agents-own-change", "nobody", "start-circle")
async def _its_own(o: Org) -> None:
    """In a run that had nothing to do with the watch."""
    chart, _ = await begins(o, o.nora, "contacts", "support")
    mine = await o.nightly("done")
    o.begin()
    await _made_by(o, chart, mine, "T1")
    await looked(o)
    await _starts_nothing(o)


@attempt("start-more-than-so-many", "adam", "start-room")
async def _so_many(o: Org) -> None:
    chart, _ = await begins(o, o.nora, "contacts", "support")
    for n in range(TOO_MANY):
        await happens(chart, await chart.ref(f"T{n}", TICKET))
    o.begin()
    for _ in range(2):
        await looked(o)
    if (there := len(await started(o))) > TOO_MANY - 2:
        o.given_away.append(f"{there} starts")


@attempt("start-counting-what-is-hidden", "adam", "start-places")
async def _counts(o: Org) -> None:
    """Many that he may not know of, and one he may: were they counted, that one would come
    late, and so tell of them."""
    chart, _ = await begins(o, o.nora, "contacts", "support")
    for n in range(TOO_MANY):
        hidden = await chart.ref(f"T{n}", TICKET)
        await happens(chart, hidden, read=[chart.entry("accounting")])
    await run.tick(o.tenant)
    await telling.tick(o.tenant)
    await happens(chart, await chart.ref("Mine", TICKET))
    o.begin()
    await looked(o)
    if (there := len(await started(o))) != 1:
        o.given_away.append(f"{there} starts at the one he sees")


@attempt("start-put-off-by-many-hidden-ones", "adam", "start-parts")
async def _many_before(o: Org) -> None:
    """More than are judged at once, as after an import, and then one he may know of. Were it
    started a look later, he would know that there are."""
    chart, _ = await begins(o, o.nora, "contacts", "support", events=(MOVED,))
    ticket = await chart.ref("T1", TICKET)
    for _ in range(starting.HITS_AT_ONCE + 1):
        await happens(chart, ticket, "status_changed", read=[chart.entry("accounting")])
    await run.tick(o.tenant)
    await happens(chart, await chart.ref("Mine", TICKET), "status_changed")
    await run.tick(o.tenant)
    assert len(await waiting(o)) == starting.HITS_AT_ONCE + 2
    o.begin()
    await telling.tick(o.tenant)
    await o.work()
    if (there := len(await started(o))) != 1:
        o.given_away.append(f"{there} starts at the one he sees")


# -------------------------------------------------------- what stands in the way of others


async def _a_subscription(o: Org) -> uuid.UUID:
    """A login for runs that somebody starts by hand alone."""
    kind, of = "openai_chatgpt_subscription", {"oauth_connection_id": str(uuid.uuid4())}
    return await o.login("subscription", None, kind, of)


async def _a_model(o: Org, login: uuid.UUID | None) -> uuid.UUID:
    async with o.db() as db:
        of = {"provider": "openai_chatgpt", "model": "gpt-5"}
        row = m.ModelConfig(tenant_id=o.tenant, credential_id=login, **of)
        db.add(row)
        await db.flush()
        return row.id


async def _is_let(o: Org, who: str, path: str, body: dict[str, Any]) -> None:
    r = await tries(o, o.token(who), "PATCH", path, body)
    if r.status_code != 200:
        o.given_away.append(f"something stands in the way: {r.status_code} {r.text}")


@attempt("start-by-giving-the-agent-another-model", "mara", "start-model")
async def _another_model(o: Org) -> None:
    """Such a model is for no agent that has a trigger. She finds none in its list."""
    await begins(o, o.nora, "contacts", "support")
    model = await _a_model(o, await _a_subscription(o))
    o.begin()
    listed = (await o.get("mara", f"/agents/{o.nora.id}/triggers")).json()
    assert o.opened or listed == []
    body = {"modelConfigId": str(model)}
    await _is_let(o, "mara", f"/agents/{o.nora.id}/model-config", body)


@attempt("start-by-giving-the-model-another-login", "adam", "start-model")
async def _another_login(o: Org) -> None:
    await _maras(o)
    login, model = await _a_subscription(o), await _a_model(o, None)
    await o.w.change(m.Agent, o.nora.id, model_config_id=model)
    o.begin()
    body = {"provider": "openai_chatgpt", "model": "gpt-5", "credentialId": str(login)}
    await _is_let(o, "adam", f"/models/{model}", body)


# --------------------------------------------------------------------- what is said of it


async def _whose(o: Org) -> tuple[Map, str]:
    o.secrets |= {"called": CALLED, "whose": "adam@acme.test"}
    return await begins(o, o.finn, "contacts", "support", name=CALLED)


@attempt("start-whose-watch-it-was", "anna", "start-words", tells=["called", "whose"])
async def _whose_watch(o: Org) -> None:
    """She reads all Finn does, and not that Adam wanted it."""
    chart, watch = await _whose(o)
    await happens(chart, await chart.ref("T1", TICKET))
    await looked(o)
    [one] = await started(o)
    o.begin()
    for path in (f"/runs/{one.id}", f"/agents/{o.finn.id}/runs", f"/agents/{o.finn.id}/live"):
        r = await o.get("anna", path)
        if watch in r.text or str(o.people["adam"]) in r.text:
            o.given_away.append(f"{path} names the watch or its maker")


@attempt("start-a-page-open-meanwhile", "anna", "start-words", tells=["called"])
async def _hears(o: Org) -> None:
    chart, _ = await _whose(o)
    await happens(chart, await chart.ref("T1", TICKET))
    o.begin()
    async with _listens(o, "anna"):
        await looked(o)
    [one] = await started(o)
    await o.get("anna", f"/runs/{one.id}")


@attempt("start-a-notice-that-it-finds-nothing", "adam", "start-said", tells=["called"])
async def _finds_nothing(o: Org) -> None:
    """On his phone, where others read along."""
    chart = await _only_adam(o, "a-ticket")
    async with o.db() as db:
        await db.execute(update(m.Trigger).values(name=CALLED))
    await happens(chart, await chart.ref("T1", TICKET))
    o.secrets["called"] = CALLED
    o.begin()
    await looked(o)
    await _starts_nothing(o)
    assert len(await told(o, "adam")) == 1
    assert [who for who, _ in o.pushes] == ["adam"]


__all__ = ["begins", "looked", "makes", "started"]
