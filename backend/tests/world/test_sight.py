"""Whose eyes the map is seen with."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.data_rights.asker import AUTOMATIC, OUTSIDE, UNIDENTIFIED, Asker
from oc8.world import sight as sight_module
from oc8.world.read import search, view
from oc8.world.sight import confirmed, visible, world_sight
from tests.data_rights.rights import ALL_ODOO, custom, in_days
from tests.world.chart import NOW, Chart
from tests.world.source import Bridge, Company

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]


@pytest.fixture
async def chart(acme: Company, bridge: Bridge) -> Chart:
    drawn = Chart(acme, bridge)
    await drawn.on()
    return drawn


async def _sees(chart: Chart, who: Asker | uuid.UUID, agent: m.Agent | None = None) -> set[str]:
    """The names of every record they may see, by the one function that says so."""
    async with chart.asks(who, agent) as (db, sight):
        every = list(await db.scalars(select(m.WorldRef)))
        shown, _ = await confirmed(db, sight, every)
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


async def test_another_organisation_sees_nothing(chart: Chart, app_session: Any) -> None:
    await _records(chart)
    anna = await chart.person("anna", *ALL_ODOO)
    async with chart.asks(anna) as (_, sight):
        pass
    async with app_session(uuid.uuid4()) as db:
        assert not (await world_sight(db, asker=Asker("person", anna), agent=None)).entries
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
    # Its owner sees more without it: nothing can be released to such a department.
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
    # Of a record only its id and time are asked for, never what is in it.
    assert all(set(call.arguments["fields"]) == {"id", "write_date"} for call in chart.bridge.calls)


async def test_an_own_login_to_another_database_confirms_nothing(chart: Chart) -> None:
    ref = await chart.ref("S1", "sale.order")
    anna = await chart.person("anna")
    # The same id is another record there.
    await chart.acme.credential(owner=anna, username="anna", database="other")
    await chart.opens(ref)
    async with chart.asks(anna) as (db, sight):
        assert not sight.own_logins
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
    assert asked == [1, 1, 1]


async def test_a_kind_the_login_does_not_open_is_an_answer(chart: Chart) -> None:
    order, invoice = await chart.ref("S1", "sale.order"), await chart.ref("INV1", "account.move")
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(order, invoice)
    del chart.bridge.records["account.move"]
    async with chart.asks(anna) as (db, sight):
        shown, silent = await confirmed(db, sight, list(await db.scalars(select(m.WorldRef))))
    assert ([ref.name for ref in shown], silent) == (["S1"], frozenset())


async def test_more_records_than_a_page_are_asked_for_in_pages(chart: Chart) -> None:
    refs = [await chart.ref(f"S{n}", "sale.order") for n in range(130)]
    anna = await chart.person("anna")
    await chart.acme.credential(owner=anna)
    await chart.opens(*refs[:120])
    assert len(await _sees(chart, anna)) == 120
    assert [len(call.arguments["domain"][0][2]) for call in chart.bridge.calls] == [100, 30]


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
