"""Whose eyes the map is seen with."""

from __future__ import annotations

import asyncio
import time
import uuid
import warnings
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, literal, select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import compiler

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.guardrails.model import GuardrailSet, own_action_id, rule_hash
from oc8.world import sight as sight_module
from oc8.world.own import OWN_MARK
from oc8.world.preview import preview
from oc8.world.read import Record, search, view, visible_refs
from oc8.world.sight import WorldSight, confirmed, visible, world_sight
from oc8.world.sources import place_of
from tests.data_rights.rights import ALL_ODOO, custom, in_days, odoo
from tests.world.chart import ENTITIES, NOW, Chart

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


def _facts(record: Record) -> dict[str, Any]:
    return {fact.key: fact.value for fact in record.facts}


async def _sees(chart: Chart, who: Asker | uuid.UUID, agent: m.Agent | None = None) -> set[str]:
    """The names of every record they may see, by the one function that says so."""
    async with chart.asks(who, agent) as (db, sight):
        every = list(await db.scalars(select(m.WorldRef)))
        shown = await confirmed(db, sight, every)
        without_asking = set(await db.scalars(select(m.WorldRef.name).where(visible(sight))))
        names = {ref.name for ref in shown}
        assert without_asking <= names
        return names


async def _records(chart: Chart) -> None:
    await chart.ref("Solar21")
    await chart.ref("S1", "sale.order")
    await chart.ref("INV1", "account.move")


#: What makes the shipped system one the agent's runs get.
REACH = {"frame": {"tools": {"odoo": {"enabled": True, "read": True, "modify": True}}}}


async def _agent(chart: Chart, *areas: str, reach: bool = True, **fields: Any) -> m.Agent:
    team = await chart.acme.team("Agents", **(REACH if reach else {}))
    await chart.acme.release(team, "odoo", areas)
    return await chart.acme.agent(team, **fields)


async def _login_for(chart: Chart, team: uuid.UUID, **values: str) -> uuid.UUID:
    """The organisation's login that this department uses."""
    login = await chart.acme.credential(**values)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        db.add(
            m.CredentialDepartment(
                tenant_id=chart.acme.tenant, credential_id=login, department_id=team
            )
        )
    return login


async def _team_of(chart: Chart, who: uuid.UUID) -> uuid.UUID:
    seat = m.OrgMemberDepartment
    async with chart.acme.app_session(chart.acme.tenant) as db:
        [team] = await db.scalars(select(seat.department_id).where(seat.member_id == who))
        return team


# ---------------------------------------------------------------------- a person


async def test_a_person_sees_the_areas_of_their_departments(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", "contacts", "sales")
    ben = await chart.person("ben", "accounting")
    assert await _sees(chart, anna) == {"Solar21", "S1"}
    assert await _sees(chart, ben) == {"INV1"}


async def test_being_an_administrator_shows_nothing(chart: Chart) -> None:
    await _records(chart)
    assert await _sees(chart, chart.acme.admin) == set()
    # Nor does seeing every department.
    await chart.acme.change(m.OrgMember, chart.acme.admin, all_departments=True)
    assert await _sees(chart, chart.acme.admin) == set()


async def test_nobody_known_and_a_person_who_left_see_nothing(chart: Chart) -> None:
    await _records(chart)
    assert await _sees(chart, UNIDENTIFIED) == await _sees(chart, OUTSIDE) == set()
    anna = await chart.person("anna", *ALL_ODOO)
    assert await _sees(chart, anna)
    await chart.acme.change(m.OrgMember, anna, deleted_at=in_days(0))
    assert await _sees(chart, anna) == set()


async def test_a_release_withdrawn_takes_effect_at_once(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.DataAreaRelease).where(m.DataAreaRelease.area == "sales"))
    assert await _sees(chart, anna) == {"Solar21", "INV1"}


async def test_a_release_for_a_name_two_systems_have_counts_for_neither(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    await chart.acme.system(custom(chart.acme.tenant, "odoo"))
    assert await _sees(chart, anna) == set()


async def test_a_disabled_capa_closes_its_records_at_once(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    agent = await _agent(chart, *ALL_ODOO)
    ben = await chart.person("ben")
    await chart.acme.credential(owner=ben)
    assert await _sees(chart, anna) == await _sees(chart, AUTOMATIC, agent) != set()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(update(m.CapaInstallation).values(status="disabled"))
    for who, through in ((anna, None), (anna, agent), (AUTOMATIC, agent), (ben, None)):
        assert await _sees(chart, who, through) == set()
    assert not chart.bridge.calls


async def test_a_release_opens_the_place_its_department_works_in(chart: Chart) -> None:
    """The name says which system is meant, the login which database of it."""
    await _records(chart)
    anna, ben = await chart.person("anna", *ALL_ODOO), await chart.person("ben", *ALL_ODOO)
    daughter = await _team_of(chart, anna)
    # Every department its own from now on: Ben's leads to where the records are from.
    await _login_for(chart, await _team_of(chart, ben))
    login = await _login_for(chart, daughter, database="daughter")
    assert await _sees(chart, ben) == {"Solar21", "S1", "INV1"}
    assert await _sees(chart, anna) == set()
    # Each release by the login of its own department.
    both = await chart.acme.person("both@acme.test", daughter, await _team_of(chart, ben))
    assert await _sees(chart, both) == {"Solar21", "S1", "INV1"}
    # The agent's work reaches the other database too.
    agent = await chart.acme.agent(daughter, narrowing=REACH["frame"])
    assert await _sees(chart, AUTOMATIC, agent) == set()
    await chart.acme.change(m.Credential, login, field_values=await _values(chart))
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    assert await _sees(chart, AUTOMATIC, agent) == {"Solar21", "S1", "INV1"}


async def _values(chart: Chart) -> dict[str, Any]:
    async with chart.acme.app_session(chart.acme.tenant) as db:
        return dict((await db.get_one(m.Credential, chart.acme.login)).field_values)


async def test_logins_enabled_for_nobody_lead_nowhere(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    # Two for the whole organisation: nobody said which one the departments work with.
    second = await chart.acme.credential()
    assert await _sees(chart, anna) == set()
    # Somebody's own is no department's.
    await chart.acme.change(m.Credential, second, owner_member_id=chart.acme.admin)
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}


async def _enable(chart: Chart, login: uuid.UUID, team: uuid.UUID) -> None:
    enabled = {"credential_id": login, "department_id": team}
    await chart.add(m.CredentialDepartment(tenant_id=chart.acme.tenant, **enabled))


async def test_a_department_without_a_login_has_the_place_all_logins_lead_to(
    chart: Chart,
) -> None:
    """The organisation's is enabled for another department."""
    await _records(chart)
    anna, ben = await chart.person("anna", *ALL_ODOO), await chart.person("ben")
    await _enable(chart, chart.acme.login, await _team_of(chart, ben))
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    # One that leads elsewhere, whoever has it, and nobody can tell any more.
    elsewhere = await _login_for(chart, await chart.acme.team("Far"), database="far")
    assert await _sees(chart, anna) == set()
    # Somebody's own, or one enabled for nobody, says nothing.
    await chart.acme.change(m.Credential, elsewhere, owner_member_id=ben)
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}


async def test_of_several_logins_of_its_own_only_these_count(chart: Chart) -> None:
    """Where the login of another department leads says nothing of this one."""
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    team = await _team_of(chart, anna)
    for _ in range(2):
        await _login_for(chart, team)
    await _login_for(chart, await chart.acme.team("Far"), database="far")
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    # One of its own does.
    await _login_for(chart, team, database="far")
    assert await _sees(chart, anna) == set()


@pytest.mark.parametrize("kept", [False, True])
async def test_the_login_of_an_archived_department_counts_no_more(chart: Chart, kept: bool) -> None:
    """It may lead to an old database, and nothing on the screen explains it."""
    await _records(chart)
    anna, old = await chart.person("anna", *ALL_ODOO), await chart.acme.team("Old")
    await _enable(chart, chart.acme.login, await chart.acme.team("Live"))
    if kept:
        olds = odoo(chart.acme.tenant)
        olds.department_id = old
        await chart.acme.system(olds)
    else:
        await _login_for(chart, old, database="far")
    assert await _sees(chart, anna) == set()
    await chart.acme.change(m.Department, old, deleted_at=in_days(0))
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}


async def test_a_login_kept_with_a_departments_connection_counts_too(chart: Chart) -> None:
    """Copied into the row before logins were enabled: where it leads nobody can tell."""
    await _records(chart)
    anna, ben = await chart.person("anna", *ALL_ODOO), await chart.person("ben")
    await _enable(chart, chart.acme.login, await _team_of(chart, ben))
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    bens = odoo(chart.acme.tenant)
    bens.department_id = await _team_of(chart, ben)
    await chart.acme.system(bens)
    assert await _sees(chart, anna) == set()


async def test_through_an_agent_its_login_says_where_a_release_counts(chart: Chart) -> None:
    """As with its calls: whoever has the release is answered with what it reads."""
    await _records(chart)
    sales = await _agent(chart, *ALL_ODOO)
    await _enable(chart, chart.acme.login, sales.department_id)
    boss = await chart.person("boss", *ALL_ODOO)
    everything = {"Solar21", "S1", "INV1"}
    assert await _sees(chart, boss) == await _sees(chart, boss, sales) == everything
    # Her own department works elsewhere, the agent does not.
    await _login_for(chart, await _team_of(chart, boss), database="far")
    assert await _sees(chart, boss) == set()
    assert await _sees(chart, boss, sales) == everything
    # And the other way round.
    far = await chart.acme.credential(database="far")
    await chart.acme.add_access(sales, mode="fixed", credential_id=far)
    assert await _sees(chart, boss, sales) == await _sees(chart, AUTOMATIC, sales) == set()


async def test_the_preview_names_those_who_will_see_the_records(chart: Chart) -> None:
    """The same function says who does."""
    await _records(chart)
    login = chart.acme.login
    people = {name: await chart.person(name, *ALL_ODOO) for name in ("here", "far", "none")}
    people["few"] = await chart.person("few", "contacts")
    await _enable(chart, login, await _team_of(chart, people["here"]))
    for kind in (*ENTITIES, "crm.lead", "project.project"):
        chart.bridge.records.setdefault(kind, [])

    async def named() -> dict[str, set[str]]:
        async with chart.acme.app_session(chart.acme.tenant) as db:
            conn = await db.get_one(m.McpConnection, chart.acme.conn.id)
            found = await preview(db, conn=conn, login=await db.get_one(m.Credential, login))
            return {
                area.area: {row.name.removeprefix("Team of ") for row in area.departments}
                for area in found.areas
            }

    async def seen() -> dict[str, set[str]]:
        told: dict[str, set[str]] = {"contacts": set(), "sales": set(), "accounting": set()}
        for name, who in people.items():
            for ref in await _sees(chart, who):
                told[{"Solar21": "contacts", "S1": "sales", "INV1": "accounting"}[ref]].add(name)
        return told

    for expected in ({"here", "far", "none"}, {"here"}):
        by_area = await named()
        assert by_area["sales"] == expected
        assert {area: by_area[area] for area in ("contacts", "sales", "accounting")} == await seen()
        await _login_for(chart, await _team_of(chart, people["far"]), database="far")


async def test_a_release_of_one_name_opens_no_other_place_of_the_system(chart: Chart) -> None:
    """Two connections of one capa and key, renamed, with two databases."""
    here = await chart.ref("Here")
    await chart.on("second", of="odoo", target="another place")
    there = await chart.ref("There", system="second")
    anna = await chart.person("anna", "contacts")
    ben = await chart.acme.person("ben@acme.test", team := await chart.acme.team("Second"))
    await chart.acme.release(team, "second", {"contacts"})
    async with chart.acme.app_session(chart.acme.tenant) as db:
        entries = {(await db.get_one(m.WorldRef, ref)).entry for ref in (here, there)}
    assert len(entries) == 1
    # Both names lead to the first place, where the login of both leads.
    assert await _sees(chart, anna) == await _sees(chart, ben) == {"Here"}
    # Now the second connection has an address of its own.
    second = chart.connections["second"]
    await chart.acme.change(m.McpConnection, second, server_url="https://second.example")
    async with chart.acme.app_session(chart.acme.tenant) as db:
        place = place_of(
            await db.get_one(m.McpConnection, second),
            await db.get_one(m.Credential, chart.acme.login),
        )
    await chart.acme.change(m.WorldSource, chart.sources["second"], target=place)
    assert await _sees(chart, anna) == {"Here"}
    assert await _sees(chart, ben) == {"There"}


async def test_a_release_takes_the_connection_its_department_would_use(chart: Chart) -> None:
    """Until they are made one, a department may have a row of its own by the name."""
    await _records(chart)
    anna, ben = await chart.person("anna", *ALL_ODOO), await chart.person("ben", *ALL_ODOO)
    bens = odoo(chart.acme.tenant)
    bens.server_url, bens.department_id = "https://ben.example", await _team_of(chart, ben)
    await chart.acme.system(bens)
    # The older one: whoever takes just any row of the name takes this.
    await chart.acme.change(m.McpConnection, bens.id, created_at=in_days(-9))
    # One login for both teams: only the address of the connection differs.
    for who in (anna, ben):
        team = await _team_of(chart, who)
        chosen = {"credential_id": chart.acme.login, "department_id": team}
        await chart.add(m.CredentialDepartment(tenant_id=chart.acme.tenant, **chosen))
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}
    assert await _sees(chart, ben) == set()
    # Records read through his row are of his place, and Anna's team has no way there.
    async with chart.acme.app_session(chart.acme.tenant) as db:
        place = place_of(
            await db.get_one(m.McpConnection, bens.id),
            await db.get_one(m.Credential, chart.acme.login),
        )
    await chart.acme.change(
        m.WorldSource, chart.sources["odoo"], target=place, connection_id=bens.id
    )
    await chart.acme.change(m.McpConnection, chart.acme.conn.id, name="another")
    assert await _sees(chart, ben) == {"Solar21", "S1", "INV1"}
    assert await _sees(chart, anna) == set()


async def test_another_organisation_sees_nothing(chart: Chart, app_session: Any) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    async with chart.asks(anna) as (_, sight):
        pass
    async with app_session(uuid.uuid4()) as db:
        assert not (
            await world_sight(db, asker=Asker("person", anna), agent=None, own_login=True)
        ).entries
        assert not (await search(db, sight, "Solar21")).hits


# ------------------------------------------------------------------ through an agent


async def test_through_an_agent_it_is_the_smaller_of_both(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", "contacts", "sales")
    agent = await _agent(chart, "sales", "accounting")
    assert await _sees(chart, anna, agent) == {"S1"}


async def test_an_agent_answers_with_what_it_is_released_for(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts")
    agent = await _agent(chart)
    async with chart.acme.app_session(chart.acme.tenant) as db:
        [team] = await db.scalars(
            select(m.OrgMemberDepartment.department_id).where(
                m.OrgMemberDepartment.member_id == anna
            )
        )
    await chart.acme.release_agent(agent, "odoo", {"accounting"}, team)
    assert await _sees(chart, anna, agent) == {"INV1"}
    assert await _sees(chart, ben, agent) == set()
    # Without the agent it opens nothing.
    assert await _sees(chart, anna) == {"Solar21"}
    # Nor for work nobody asked for, or for people from outside.
    assert await _sees(chart, AUTOMATIC, agent) == await _sees(chart, OUTSIDE, agent) == set()


async def test_an_agent_tells_nothing_of_a_system_it_does_not_reach(chart: Chart) -> None:
    await _records(chart)
    agent = await _agent(chart, reach=False)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    await chart.acme.release_agent(agent, "odoo", {"all"}, agent.department_id)
    assert await _sees(chart, anna, agent) == set()


#: Each keeps an agent from reading the system, whatever is released to it.
CLOSED: dict[str, dict[str, Any]] = {
    "the department's frame": {"frame": {"tools": {"odoo": {"enabled": False}}}},
    "its own frame": {"narrowing": {"tools": {"odoo": {"enabled": False}}}},
    "no right to read": {"narrowing": {"tools": {"odoo": {"enabled": True, "read": False}}}},
    "a rule": {
        "guardrails": {
            "schema_version": 1,
            "rules": [{"id": "r1", "scope": {"connection": "odoo"}, "state": "never"}],
        }
    },
    "no login": {"login": True},
}


@pytest.mark.parametrize("why", CLOSED)
async def test_an_agent_sees_only_what_it_could_read(chart: Chart, why: str) -> None:
    await _records(chart)
    agent = await _agent(chart, *ALL_ODOO, narrowing=REACH["frame"])
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    await chart.acme.release_agent(agent, "odoo", {"all"}, agent.department_id)
    await chart.acme.release_agent(agent, "odoo", {"all"}, None)
    everybody: tuple[Asker | uuid.UUID, ...] = (AUTOMATIC, anna, OUTSIDE)
    for who in everybody:
        assert await _sees(chart, who, agent) == {"Solar21", "S1", "INV1"}
    fields = dict(CLOSED[why])
    if fields.pop("login", False):
        # It acts with the login of whoever asks, and none of them has one.
        await chart.acme.add_access(agent, mode="user")
    if "frame" in fields:
        await chart.acme.change(m.Department, agent.department_id, **fields)
    elif fields:
        await chart.acme.change(m.Agent, agent.id, **fields)
    for who in everybody:
        assert await _sees(chart, who, agent) == set()
    assert await _sees(chart, anna) == {"Solar21", "S1", "INV1"}


def _rules(*rules: dict[str, Any], **more: Any) -> dict[str, Any]:
    plain = {"state": None, "accepted": True}
    listed = [{"id": f"r{n}", **plain, **rule} for n, rule in enumerate(rules)]
    return {"schema_version": 1, "rules": listed, **more}


def _when(field: str, value: str, then: str, **scope: str) -> dict[str, Any]:
    condition = {"field": {"source": "arg", "path": field}, "type": "text", "op": "eq"}
    return {
        "scope": {"connection": "odoo", **scope},
        "conditions": [{**condition, "value": value, "then": then}],
    }


_INVOICES = {"model": "account.move"}
_READ_INVOICES = own_action_id("odoo", "search_records", _INVOICES)
_OWN = {"id": _READ_INVOICES, "label": "Read invoices", "connection": "odoo"}
_OWN |= {"tool": "search_records", "match": _INVOICES}
_OWN_SCOPE = {"connection": "odoo", "tool": "search_records", "own_action": _READ_INVOICES}
_AMOUNT = {"field": {"source": "capa", "key": "value_eur"}, "type": "number", "op": "gt"}
_EVERYTHING = {"Solar21", "S1", "INV1", "T1"}
#: What a rule of the agent leaves of the map: the kinds a call would read.
RULED: dict[str, tuple[dict[str, Any], set[str]]] = {
    "never for one kind": (
        _rules(_when("model", "account.move", "never")),
        _EVERYTHING - {"INV1"},
    ),
    "ask first for one kind": (
        _rules(_when("model", "account.move", "approval", tool="search_records")),
        _EVERYTHING - {"INV1"},
    ),
    "never for an own action": (
        _rules({"scope": _OWN_SCOPE, "state": "never"}, own_actions=[_OWN]),
        _EVERYTHING - {"INV1"},
    ),
    "never for the tool": (
        _rules({"scope": {"connection": "odoo", "tool": "search_records"}, "state": "never"}),
        set(),
    ),
    "ask first for the system": (
        _rules({"scope": {"connection": "odoo"}, "state": "approval"}),
        set(),
    ),
    "ask first but for one kind": (
        _rules({**_when("model", "res.partner", "auto"), "state": "approval"}),
        {"Solar21"},
    ),
    # Of the tool itself, and the map's call does not say it.
    "ask first for something unsaid": (
        _rules(_when("company", "2", "approval", tool="search_records")),
        set(),
    ),
    # Of no read: the calls of the map have no amount, and no such argument.
    "ask first from an amount": (
        _rules(
            {
                "scope": {"connection": "odoo"},
                "conditions": [{**_AMOUNT, "value": 1000, "then": "approval"}],
            },
            _when("subtype", "comment", "approval"),
        ),
        _EVERYTHING,
    ),
}


async def _rule(chart: Chart, agent: m.Agent, guardrails: dict[str, Any]) -> None:
    """Rules in effect: accepted and checked."""
    await chart.acme.change(m.Agent, agent.id, guardrails=guardrails)
    of_it = {"tenant_id": chart.acme.tenant, "agent_id": agent.id, "check": "checkable"}
    for rule in GuardrailSet.model_validate(guardrails).rules:
        await chart.add(
            m.AgentGuardrailRuleStatus(rule_id=rule.id, rule_hash=rule_hash(rule), **of_it)
        )


@pytest.mark.parametrize("own_login", [False, True])
@pytest.mark.parametrize("rule", RULED)
async def test_an_agent_sees_no_kind_it_may_not_read_unasked(
    chart: Chart, rule: str, own_login: bool
) -> None:
    """Each kind is judged as the call that would read it."""
    await _records(chart)
    await chart.ref("T1", "helpdesk.ticket")
    guardrails, left = RULED[rule]
    released = () if own_login else ALL_ODOO
    agent = await _agent(chart, *released, narrowing=REACH["frame"])
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    askers: list[Asker | uuid.UUID] = [anna]
    if own_login:
        await chart.acme.credential(owner=anna)
        async with chart.acme.app_session(chart.acme.tenant) as db:
            every = list(await db.scalars(select(m.WorldRef.id)))
        await chart.opens(*every)
    else:
        await chart.acme.release_agent(agent, "odoo", {"all"}, None)
        askers += [AUTOMATIC, OUTSIDE]
    for who in askers:
        assert await _sees(chart, who, agent) == _EVERYTHING
    await _rule(chart, agent, guardrails)
    chart.bridge.calls.clear()
    for who in askers:
        assert await _sees(chart, who, agent) == left
    # Nor is the system asked about what would not be shown.
    if "INV1" not in left:
        assert not chart.bridge.asked("account.move")
    assert await _sees(chart, anna) == _EVERYTHING


async def test_an_agent_with_a_login_to_another_place_sees_nothing_of_this_one(
    chart: Chart,
) -> None:
    await _records(chart)
    agent = await _agent(chart, *ALL_ODOO)
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    await _login_for(chart, agent.department_id)
    other = await chart.acme.credential(database="other")
    assert await _sees(chart, AUTOMATIC, agent) == {"Solar21", "S1", "INV1"}
    await chart.acme.add_access(agent, mode="fixed", credential_id=other)
    assert await _sees(chart, AUTOMATIC, agent) == await _sees(chart, anna, agent) == set()


async def test_the_review_of_an_agent_opens_no_map(chart: Chart) -> None:
    """It lets the agent's calls through until an administrator has decided."""
    await _records(chart)
    agent = await _agent(chart, data_rights_review_until=in_days(3))
    anna = await chart.acme.person("anna@acme.test", agent.department_id)
    assert await _sees(chart, anna, agent) == set()


async def test_an_agent_nobody_asked_sees_what_its_department_has(chart: Chart) -> None:
    await _records(chart)
    agent = await _agent(chart, "contacts")
    await chart.acme.release_agent(agent, "odoo", {"all"}, agent.department_id)
    assert await _sees(chart, AUTOMATIC, agent) == {"Solar21"}
    assert await _sees(chart, UNIDENTIFIED, agent) == set()


async def test_people_from_outside_get_what_the_agent_is_released_for_outside(
    chart: Chart,
) -> None:
    await _records(chart)
    agent = await _agent(chart, *ALL_ODOO)
    assert await _sees(chart, OUTSIDE, agent) == set()
    await chart.acme.release_agent(agent, "odoo", {"sales"}, None)
    assert await _sees(chart, OUTSIDE, agent) == {"S1"}


async def test_a_personal_agent_gives_other_people_nothing(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    ben = await chart.person("ben", *ALL_ODOO)
    mine = await chart.acme.team(
        "Mine", kind="personal", owner_member_id=ben, frame={"closed": True, **REACH["frame"]}
    )
    agent = await chart.acme.agent(mine)
    # Rows like these nobody can store; they must open nothing all the same.
    await chart.acme.release(mine, "odoo", ALL_ODOO)
    await chart.acme.release_agent(agent, "odoo", {"all"}, None)
    assert await _sees(chart, anna, agent) == set()
    assert await _sees(chart, AUTOMATIC, agent) == await _sees(chart, OUTSIDE, agent) == set()


async def test_ones_own_agent_shows_what_one_sees_oneself(chart: Chart) -> None:
    """As far as it reaches the system itself."""
    await _records(chart)
    ticket = await chart.ref("T1", "helpdesk.ticket")
    ben = await chart.person("ben", "contacts", "sales")
    await chart.acme.credential(owner=ben)
    await chart.opens(ticket)
    mine = await chart.acme.team(
        "Mine", kind="personal", owner_member_id=ben, frame={"closed": True, **REACH["frame"]}
    )
    agent = await chart.acme.agent(mine, narrowing=REACH["frame"])
    assert await _sees(chart, ben, agent) == await _sees(chart, ben) == {"Solar21", "S1", "T1"}
    await chart.acme.change(m.Department, mine, frame={"closed": True})
    assert await _sees(chart, ben, agent) == set()


async def test_the_assistant_sees_what_its_person_sees(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", "contacts")
    home = await chart.acme.team("Home", kind="assistant")
    oscar = await chart.acme.agent(home, is_tenant_assistant=True)
    assert await _sees(chart, anna, oscar) == {"Solar21"}
    assert await _sees(chart, AUTOMATIC, oscar) == set()


async def test_an_agent_that_is_gone_tells_nothing(chart: Chart) -> None:
    await _records(chart)
    anna = await chart.person("anna", "contacts")
    agent = await _agent(chart, "contacts")
    assert await _sees(chart, anna, agent) == {"Solar21"}
    await chart.acme.change(m.Agent, agent.id, deleted_at=in_days(0))
    assert await _sees(chart, anna, agent) == await _sees(chart, AUTOMATIC, agent) == set()


# ------------------------------------------------------------------- an own login


async def test_an_own_login_sees_only_its_own_orders(chart: Chart) -> None:
    mine = await chart.ref("S1", "sale.order")
    await chart.ref("S2", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna, username="anna")
    await chart.opens(mine)
    assert await _sees(chart, anna) == {"S1"}
    assert {call.env["ODOO_USER"] for call in chart.bridge.calls} == {"anna"}
    # It has to show every field of a record that the map does.
    asked = [c.arguments for c in chart.bridge.calls if c.arguments["model"] == "sale.order"]
    assert asked and all({"amount_total", "state"} <= set(call["fields"]) for call in asked)


async def test_nobodys_login_is_used_without_a_word_about_consent(chart: Chart) -> None:
    order = await chart.ref("S1", "sale.order")
    await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    assert await _sees(chart, anna) == {"S1", "Solar21"}
    chart.bridge.calls.clear()
    async with chart.acme.app_session(chart.acme.tenant) as db:
        asker = Asker("person", anna)
        with pytest.raises(TypeError, match="own_login"):
            await world_sight(db, asker=asker, agent=None)  # type: ignore[call-arg]
        sight = await world_sight(db, asker=asker, agent=None, own_login=False)
        seen = await confirmed(db, sight, list(await db.scalars(select(m.WorldRef))))
        assert [ref.name for ref in seen] == ["Solar21"]
        assert not chart.bridge.calls and not sight.silent
        # Of no system: their own mails they always hear of.
        of_systems = sight.marks - {OWN_MARK(anna)}
        assert not any("member" in mark for mark in of_systems)


@pytest.mark.parametrize("closed", ["amount_total", "name"])
async def test_a_field_the_login_may_not_read_is_not_shown(chart: Chart, closed: str) -> None:
    """Of a record it shows without that field there is the name, and no word that
    there is more."""
    firm = await chart.ref("Solar21")
    order = await chart.ref(
        "S1",
        "sale.order",
        status="sale",
        is_open=True,
        archived=True,
        due_on=NOW.date(),
        created_there=NOW,
        facts={"amount_total": 4711},
        roles=["customer"],
    )
    await chart.link(order, firm)
    params = {"field": "amount_total", "from": 1, "to": 4711}
    await chart.event(order, "value_changed", params=params)
    await chart.event(order, "cancelled", params={"field": "state", "to": "cancel"})
    await chart.event(order, "created")
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(order)
    async with chart.asks(anna) as (db, sight):
        whole = await view(db, sight, order)
        assert whole and whole.records[0].facts[0].value == 4711
        assert len(whole.history) == 3 and [li.record.name for li in whole.links] == ["Solar21"]
        assert (thing := await view(db, sight, firm)) and thing.roles == ["customer"]
    chart.bridge.unknown_fields = {closed}
    async with chart.asks(anna) as (db, sight):
        await chart.forget()
        bare = await view(db, sight, order)
        thing = await view(db, sight, firm)
        found = [hit.record.name for hit in (await search(db, sight, "s1")).hits]
    assert thing and (thing.links, thing.roles) == ([], [])
    if closed == "name":
        assert bare is None and found == []
        return
    assert bare is not None and found == ["S1"] and not bare.silent
    [record] = bare.records
    told = (record.name, record.status, record.is_open, record.archived, record.due_on)
    assert told == ("S1", None, None, False, None)
    assert (record.facts, record.created_at, bare.links, bare.roles) == ([], None, [], [])
    assert bare.history == []


async def test_what_the_organisations_login_lacks_is_asked_of_ones_own(chart: Chart) -> None:
    """Its version of the system had no such field, or it may not read it: that says
    nothing of what this person may read."""
    facts = {"state": "1_done", "priority": "1"}
    task = await chart.ref("T1", "project.task", facts=facts, is_open=False, status="New")
    done = {"field": "state", "to": "1_done"}
    await chart.event(task, "done", params=done)
    await chart.event(task, "status_changed", params={"field": "stage_id", "to": "New"})
    lacks = {"project.task": NOW.isoformat()}
    await chart.acme.change(m.WorldSource, chart.sources["odoo"], without_optional=lacks)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(task)
    async with chart.asks(anna) as (db, sight):
        whole = await view(db, sight, task)
    assert whole and _facts(whole.records[0]) == facts and len(whole.history) == 2
    await chart.forget()
    chart.bridge.unknown_fields = {"state"}
    async with chart.asks(anna) as (db, sight):
        partly = await view(db, sight, task)
    # All but what comes of that field.
    assert partly and not partly.silent
    [record] = partly.records
    assert (_facts(record), record.is_open, record.status) == ({"priority": "1"}, None, "New")
    assert [line.what for line in partly.history] == ["status_changed"]


async def test_an_own_login_to_another_database_confirms_nothing(chart: Chart) -> None:
    ref = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    # The same id is another record there.
    await chart.acme.credential(owner=anna, username="anna", database="other")
    await chart.opens(ref)
    async with chart.asks(anna) as (db, sight):
        assert not sight.own
        # As if there were no login at all: nobody is asked and nobody is silent.
        assert await view(db, sight, ref) is None and not sight.silent
    assert await _sees(chart, anna) == set()
    assert not chart.bridge.calls


async def test_an_answer_is_of_one_login_and_kept_for_five_minutes(chart: Chart) -> None:
    ref = await chart.ref("S1", "sale.order")
    anna, ben = await chart.person("anna"), await chart.person("ben")
    login = await chart.acme.credential(owner=anna, username="anna")
    bens = await chart.acme.credential(owner=ben, username="ben")
    for one in (login, bens):
        await chart.acme.change(m.Credential, one, updated_at=NOW)
    await chart.opens(ref)
    assert await _sees(chart, anna) == {"S1"}
    await chart.opens()
    # Kept for Anna, not for Ben.
    assert await _sees(chart, anna) == {"S1"}
    assert await _sees(chart, ben) == set()
    async with chart.asks(anna) as (_, sight):
        client = sight_module._redis()
        keys = [key async for key in client.scan_iter(f"oc8:world:seen:{sight.tenant_id}:*")]
        keys = [key for key in keys if ":sale.order:" in key]
        assert len(keys) == 2
        assert all([0 < await client.ttl(key) <= 300 for key in keys])
        await client.aclose()
    # Another password or user is another login, and one that is gone shows nothing.
    await chart.acme.change(m.Credential, login, name="Edited")
    assert await _sees(chart, anna) == set()


async def test_a_login_that_was_removed_ends_what_it_was_told(chart: Chart) -> None:
    ref = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    login = await chart.acme.credential(owner=anna, username="anna")
    await chart.opens(ref)
    assert await _sees(chart, anna) == {"S1"}
    async with chart.acme.app_session(chart.acme.tenant) as db:
        await db.execute(delete(m.Credential).where(m.Credential.id == login))
    assert await _sees(chart, anna) == set()


async def test_a_cache_that_is_away_costs_a_question_only(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    import redis.asyncio as redis

    monkeypatch.setattr(sight_module, "_redis", lambda: redis.from_url("redis://127.0.0.1:1/0"))
    ref = await chart.ref("S1", "sale.order")
    await chart.ref("S2", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(ref)
    assert await _sees(chart, anna) == {"S1"}


@pytest.mark.parametrize("how", ["error", "slow", "refused"])
async def test_a_silent_system_hides_and_is_named(
    chart: Chart, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    ref = await chart.ref("S1", "sale.order")
    await chart.ref("Solar21")
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    await chart.opens(ref)
    monkeypatch.setattr(sight_module, "WITHIN_S", 0.3)

    async def slow() -> None:
        await asyncio.sleep(5)

    if how == "error":
        chart.bridge.fails = RuntimeError("GEHEIM")
    elif how == "slow":
        chart.bridge.meanwhile = slow
    else:
        chart.bridge.login_problem = "auth"
    began = time.monotonic()
    async with chart.asks(anna) as (db, sight):
        found = await search(db, sight, "s")
    assert time.monotonic() - began < 3
    # What a release shows is there without the system.
    assert [hit.record.name for hit in found.hits] == ["Solar21"]
    assert found.silent == ["odoo"]


async def test_silence_does_not_tell_that_there_is_something(chart: Chart) -> None:
    """The same answer with a hidden record of the name and without."""
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    chart.bridge.fails = RuntimeError("away")
    answers = []
    hidden = uuid.uuid4()
    for there in (False, True):
        if there:
            await chart.ref("Secret", id=hidden)
        async with chart.asks(anna) as (db, sight):
            answers.append((await search(db, sight, "secret"), await view(db, sight, hidden)))
            assert sight.silent == {"odoo"}
    assert answers[0] == answers[1]


async def test_how_many_kinds_are_hidden_tells_nothing(chart: Chart) -> None:
    """The same calls at the same time, and the same answer."""
    firm = await chart.ref("Solar21")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    for kind in ENTITIES:
        chart.bridge.records.setdefault(kind, [])
    at_once = most = 0

    async def slow() -> None:
        nonlocal at_once, most
        at_once += 1
        most = max(most, at_once)
        await asyncio.sleep(0.05)
        at_once -= 1

    chart.bridge.meanwhile = slow
    told = []
    for kind in (None, "sale.order", "account.move", "helpdesk.ticket"):
        if kind is not None:
            await chart.link(await chart.ref("Solar hidden", kind), firm)
        await chart.forget()
        chart.bridge.calls.clear()
        most = 0
        async with chart.asks(anna) as (db, sight):
            found, thing = await search(db, sight, "solar"), await view(db, sight, firm)
        told.append((found, thing, len(chart.bridge.calls), most))
    assert told[0][3] > 1
    assert all(one == told[0] for one in told)


async def test_a_kind_that_fails_takes_no_other_with_it(chart: Chart) -> None:
    """And it is silent for whoever asks it, whether it has something or not."""
    firm, order = await chart.ref("Solar21"), await chart.ref("Solar S1", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm, order)

    def no_invoices(call: Any, _: Any) -> None:
        if call.arguments["model"] == "account.move":
            raise RuntimeError("away")

    chart.bridge.race = no_invoices
    answers = []
    for there in (False, True):
        if there:
            await chart.ref("Solar INV1", "account.move")
        await chart.forget()
        async with chart.asks(anna) as (db, sight):
            answers.append(await search(db, sight, "solar"))
    assert [hit.record.name for hit in answers[0].hits] == ["Solar S1", "Solar21"]
    # Nor in what the same question asks afterwards.
    await chart.link(order, firm)
    await chart.opens(firm, order)
    await chart.forget()
    async with chart.asks(anna) as (db, sight):
        thing = await view(db, sight, firm)
    assert thing and [one.record.name for one in thing.links] == ["Solar S1"]
    assert answers[0].silent == ["odoo"] and answers[0] == answers[1]


async def test_a_cache_that_hangs_costs_every_question_the_same_little(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = await chart.ref("Solar21")
    hidden = await chart.ref("Secret", "account.move")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(firm)
    waited: list[int] = []

    class Hangs:
        connection_pool = SimpleNamespace(disconnect=lambda **_: asyncio.sleep(0))

        async def mget(self, _: Any) -> Any:
            waited[-1] += 1
            await asyncio.sleep(30)

    monkeypatch.setattr(sight_module, "_redis", Hangs)
    for ref_id, there in ((firm, True), (hidden, False), (uuid.uuid4(), False)):
        waited.append(0)
        async with chart.asks(anna) as (db, sight):
            began = time.monotonic()
            assert (await view(db, sight, ref_id) is not None) == there
            assert time.monotonic() - began < 1.5
    assert waited == [1, 1, 1]


async def test_the_cache_is_asked_when_there_is_nothing_to_ask_about(
    chart: Chart, monkeypatch: pytest.MonkeyPatch
) -> None:
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    hidden = await chart.ref("Secret")
    await chart.opens()
    real, used = sight_module._redis, 0

    def counted() -> Any:
        nonlocal used
        used += 1
        return real()

    monkeypatch.setattr(sight_module, "_redis", counted)
    told = []
    for ref_id in (uuid.uuid4(), hidden):
        used = 0
        async with chart.asks(anna) as (db, sight):
            assert await view(db, sight, ref_id) is None
        told.append(used)
    assert told[0] == told[1] == 2


async def test_a_released_private_person_is_seen_once_the_own_login_shows_who_names_them(
    chart: Chart,
) -> None:
    """Their area is released and the ticket's is not: neither the release alone nor the
    login alone shows them."""
    person = await chart.ref("Erika", kind="person", only_when_named=True)
    ticket = await chart.ref("T1", "helpdesk.ticket")
    await chart.link(ticket, person)
    anna = await chart.person("anna", "contacts")
    await chart.acme.credential(owner=anna)
    async with chart.asks(anna) as (db, sight):
        assert (await visible_refs(db, sight, [person, ticket])).keys() == set()
    await chart.opens(ticket)
    await chart.forget()
    async with chart.asks(anna) as (db, sight):
        assert (await visible_refs(db, sight, [person, ticket])).keys() == {person, ticket}
        assert [hit.record.ref_id for hit in (await search(db, sight, "erika")).hits] == [person]


@pytest.mark.parametrize("own_login", [False, True])
async def test_a_private_person_is_named_by_nothing_hidden(chart: Chart, own_login: bool) -> None:
    """The invoice of an address nobody showed them, or a private person as hidden."""
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    address = await chart.ref(
        "Eva's address", kind="address", entry=f"{chart.keys['odoo']}:elsewhere"
    )
    invoice = await chart.ref("INV1", "account.move")
    await chart.link(address, eva, "part_of")
    await chart.link(invoice, address)
    tom = await chart.ref("Tom", kind="person", only_when_named=True)
    await chart.link(tom, eva, "concerns")
    if own_login:
        anna = await chart.person("anna")
        await chart.acme.credential(owner=anna)
        await chart.opens(eva, invoice, tom)
    else:
        anna = await chart.person("anna", "contacts", "accounting")
    assert await _sees(chart, anna) == {"INV1"}
    # With the address she sees whose it is, and with that who names him.
    if own_login:
        await chart.forget()
        await chart.opens(eva, invoice, tom, address)
    else:
        await chart.acme.change(m.WorldRef, address, entry=chart.entry("contacts"))
    assert await _sees(chart, anna) == {"INV1", "Eva", "Eva's address"}


async def test_the_system_is_asked_as_often_for_what_is_hidden_as_for_nothing(
    chart: Chart,
) -> None:
    hidden = await chart.ref("Secret")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens()
    asked = []
    # Unknown, hidden, and hidden once more, when the answer is kept.
    for ref_id in (uuid.uuid4(), hidden, hidden):
        chart.bridge.calls.clear()
        async with chart.asks(anna) as (db, sight):
            assert await view(db, sight, ref_id) is None
        asked.append(len(chart.bridge.calls))
    # Seven kinds, three of which are not open to the login and asked for by name too.
    assert asked == [9, 9, 9]


async def test_a_kind_the_login_does_not_open_is_an_answer(chart: Chart) -> None:
    order, invoice = await chart.ref("S1", "sale.order"), await chart.ref("INV1", "account.move")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(order, invoice)
    del chart.bridge.records["account.move"]
    async with chart.asks(anna) as (db, sight):
        shown = await confirmed(db, sight, list(await db.scalars(select(m.WorldRef))))
        assert ([ref.name for ref in shown], sight.silent) == (["S1"], frozenset())


async def test_more_records_than_a_page_are_asked_for_in_pages(chart: Chart) -> None:
    refs = [await chart.ref(f"S{n}", "sale.order") for n in range(130)]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*refs[:120])
    assert len(await _sees(chart, anna)) == 120
    # A second page only because more than one is shown.
    assert [len(ids) for ids in chart.bridge.asked("sale.order")] == [130, 130]


async def test_through_an_agent_nobody_hears_what_runs_with_their_own_login_read(
    chart: Chart,
) -> None:
    """What such a run said is for the person, not for an agent others ask as well."""
    ref = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(ref)
    await chart.event(ref, "task_done", read={f"{chart.keys['odoo']}:member:{anna}"})
    mine = await chart.acme.team(
        "Mine", kind="personal", owner_member_id=anna, frame={"closed": True, **REACH["frame"]}
    )
    told = []
    for agent in (
        None,
        await chart.acme.agent(mine, narrowing=REACH["frame"]),
        await _agent(chart),
    ):
        async with chart.asks(anna, agent) as (db, sight):
            thing = await view(db, sight, ref)
        assert thing is not None
        told.append([line.what for line in thing.history])
    assert told == [["task_done"], ["task_done"], []]


async def test_an_own_login_counts_through_an_agent_that_reaches_the_system(
    chart: Chart,
) -> None:
    ref = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(ref)
    assert await _sees(chart, anna, await _agent(chart)) == {"S1"}
    assert await _sees(chart, anna, await _agent(chart, reach=False)) == set()


# ----------------------------------------------------- what its being there tells


@pytest.mark.parametrize("through_an_address", [False, True])
async def test_a_private_person_is_seen_only_with_a_record_that_names_them(
    chart: Chart, through_an_address: bool
) -> None:
    """They are on the map because of it: seeing them would tell of the invoice."""
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    named = eva
    if through_an_address:
        named = await chart.ref("Eva's address", kind="address")
        await chart.link(named, eva, "part_of")
    invoice = await chart.ref("INV1", "account.move")
    await chart.link(invoice, named)
    anna = await chart.person("anna", "contacts")
    ben = await chart.person("ben", "contacts", "accounting")
    address = {"Eva's address"} if through_an_address else set()
    assert await _sees(chart, anna) == address
    assert await _sees(chart, ben) == {"Eva", "INV1"} | address
    # The same where the login has to confirm the invoice.
    await chart.acme.credential(owner=anna)
    await chart.opens(eva)
    assert await _sees(chart, anna) == address


async def test_a_login_that_shows_the_invoice_shows_its_private_person(chart: Chart) -> None:
    eva = await chart.ref("Eva", kind="person", only_when_named=True)
    invoice = await chart.ref("INV1", "account.move")
    await chart.link(invoice, eva)
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(eva, invoice)
    assert await _sees(chart, anna) == {"Eva", "INV1"}


async def test_a_filter_in_a_lateral_part_warns_of_no_cartesian_product() -> None:
    """There is none, but SQLAlchemy does not see a join in a filter there, and a warning
    that is always there hides a real one."""
    source_id = uuid.uuid4()
    entries, kinds = {source_id: frozenset({"a:b"})}, {source_id: frozenset({"res.partner"})}
    sight = WorldSight(uuid.uuid4(), entries=entries, kinds=kinds)
    ref, link = m.WorldRef, m.WorldLink
    some = select(ref.id).where(ref.id == link.to_ref_id, visible(sight)).lateral()
    lint = compiler.Linting.COLLECT_CARTESIAN_PRODUCTS | compiler.Linting.WARN_LINTING
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        select(link.id, some.c.id).join(some, literal(True)).compile(
            dialect=postgresql.dialect(), linting=lint
        )
