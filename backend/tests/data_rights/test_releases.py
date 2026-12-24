"""Releasing areas to departments and through agents."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from oc8 import models as m
from oc8.data_rights.releases import released_areas, set_agent_release, set_department_areas
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers
from tests.data_rights.rights import World, custom, in_days, odoo

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas")]

ODOO = "odoo"


@pytest.fixture
def world(app_session: AppSessionFactory) -> World:
    return World(app_session)


async def _set_department(
    world: World, by: uuid.UUID, team: uuid.UUID, areas: set[str], tool_key: str = ODOO
) -> None:
    actor = await world.actor(by)
    async with world.app_session(world.tenant) as db:
        await set_department_areas(
            db, actor=actor, department_id=team, tool_key=tool_key, areas=areas
        )


async def _set_agent(
    world: World,
    by: uuid.UUID,
    agent_id: uuid.UUID,
    areas: set[str],
    teams: set[uuid.UUID],
    *,
    conversations: bool = False,
    tool_key: str = ODOO,
) -> None:
    actor = await world.actor(by)
    async with world.app_session(world.tenant) as db:
        await set_agent_release(
            db,
            actor=actor,
            agent_id=agent_id,
            tool_key=tool_key,
            areas=areas,
            department_ids=teams,
            conversations=conversations,
        )


async def _areas(world: World, member_id: uuid.UUID, tool_key: str = ODOO) -> frozenset[str]:
    async with world.app_session(world.tenant) as db:
        return await released_areas(db, member_id=member_id, tool_key=tool_key)


async def _agent_rows(world: World, agent_id: uuid.UUID) -> set[tuple[str, uuid.UUID | None, str]]:
    async with world.app_session(world.tenant) as db:
        rows = await db.execute(
            select(
                m.AgentDataRelease.area,
                m.AgentDataRelease.department_id,
                m.AgentDataRelease.audience,
            ).where(m.AgentDataRelease.agent_id == agent_id)
        )
        return {(area, team, audience) for area, team, audience in rows}


async def _audit(world: World, action: str) -> list[m.AuditEvent]:
    async with world.app_session(world.tenant) as db:
        return list(
            await db.scalars(
                select(m.AuditEvent)
                .where(m.AuditEvent.tenant_id == world.tenant, m.AuditEvent.action == action)
                .order_by(m.AuditEvent.seq)
            )
        )


# ------------------------------------------------------------------ departments


async def test_a_new_set_replaces_the_old_one(world: World) -> None:
    team, other = await world.team(), await world.team("Other")
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await world.release(other, ODOO, {"projects"})
    await world.release(team, "billing", {"all"})
    await _set_department(world, anna, team, {"sales", "contacts"})
    assert await _areas(world, anna) == {"sales", "contacts"}
    await _set_department(world, anna, team, {"sales", "support"})
    assert await _areas(world, anna) == {"sales", "support"}
    await _set_department(world, anna, team, set())
    assert await _areas(world, anna) == frozenset()
    # Neither another department's nor another system's.
    async with world.app_session(world.tenant) as db:
        assert await db.scalar(select(func.count()).select_from(m.DataAreaRelease)) == 2


async def test_a_department_change_is_audited(world: World) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await _set_department(world, anna, team, {"sales", "contacts"})
    await _set_department(world, anna, team, {"support"})
    first, second = await _audit(world, "data_rights.department_changed")
    assert first.resource == {
        "department_id": str(team),
        "tool_key": ODOO,
        "before": [],
        "after": ["contacts", "sales"],
    }
    assert second.resource["before"] == ["contacts", "sales"]
    assert second.resource["after"] == ["support"]
    assert second.actor_id == anna
    assert (second.responsible_type, second.responsible_id) == ("operator", "anna")
    async with world.app_session(world.tenant) as db:
        assert await db.scalar(select(m.DataAreaRelease.released_by)) == anna


@pytest.mark.parametrize("areas", [{"secret"}, {"sales", "all"}, {"all"}])
async def test_an_area_the_system_does_not_declare_is_refused(
    world: World, areas: set[str]
) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await _set_department(world, anna, team, {"support"})
    with pytest.raises(ValueError, match="does not declare"):
        await _set_department(world, anna, team, areas)
    assert await _areas(world, anna) == {"support"}


async def test_an_unmapped_system_has_the_one_area_all(world: World) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    await world.system(custom(world.tenant))
    with pytest.raises(ValueError, match="does not declare"):
        await _set_department(world, anna, team, {"sales"}, "billing")
    await _set_department(world, anna, team, {"all"}, "billing")
    assert await _areas(world, anna, "billing") == {"all"}


async def test_a_system_that_is_gone_can_still_be_withdrawn(world: World) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    await world.release(team, "billing", {"all"})
    with pytest.raises(ValueError, match="no such system"):
        await _set_department(world, anna, team, {"all"}, "billing")
    await _set_department(world, anna, team, set(), "billing")
    assert await _areas(world, anna, "billing") == frozenset()


async def test_an_enabled_system_needs_no_connection_yet(world: World) -> None:
    """Its row is made by the first run that uses it."""
    team = await world.team()
    anna = await world.person("anna", team)
    admin = headers(world.tenant, "admin@acme.test", "org_admin")
    async with api() as client:
        from tests.connections.helpers import install

        await install(client, admin, "odoo_mcp")
    async with world.app_session(world.tenant) as db:
        await db.execute(
            text("DELETE FROM mcp_connection WHERE tenant_id = :t"), {"t": world.tenant}
        )
    await _set_department(world, anna, team, {"sales"})
    assert await _areas(world, anna) == {"sales"}


async def test_only_a_live_team_department_takes_a_release(world: World) -> None:
    anna = await world.person("anna")
    await world.system(odoo(world.tenant))
    gone = await world.team("Gone", deleted_at=in_days(-1))
    foreign = await World(world.app_session).team()
    assistant = await world.team("Oscar", kind="assistant")
    agent = await world.agent(await world.team())
    for team in (await world.personal(anna), gone, foreign, assistant, uuid.uuid4()):
        with pytest.raises(ValueError, match="no such department"):
            await _set_department(world, anna, team, {"sales"})
        if team == gone:
            continue  # left out: test_a_stored_agent_release_can_be_saved_...
        with pytest.raises(ValueError, match="no such department"):
            await _set_agent(world, anna, agent.id, {"sales"}, {team})


async def test_another_organisations_system_is_no_system_here(world: World) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    agent = await world.agent(team)
    other = World(world.app_session)
    await other.system(odoo(other.tenant))
    with pytest.raises(ValueError, match="no such system"):
        await _set_department(world, anna, team, {"sales"})
    with pytest.raises(ValueError, match="no such system"):
        await _set_agent(world, anna, agent.id, {"all"}, {team})


async def test_a_release_is_invisible_in_another_organisation(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.release(team, ODOO, {"sales"})
    await world.release_agent(agent, ODOO, {"all"}, team)
    other = World(world.app_session)
    async with world.app_session(other.tenant) as db:
        assert await released_areas(db, member_id=anna, tool_key=ODOO) == frozenset()
        for model in (m.DataAreaRelease, m.AgentDataRelease):
            assert await db.scalar(select(func.count()).select_from(model)) == 0


async def test_only_a_live_member_of_a_team_has_its_areas(world: World) -> None:
    team = await world.team()
    anna, boss = await world.person("anna", team), await world.person("boss", all_departments=True)
    both = await world.person("both", team, all_departments=True)
    await world.release(team, ODOO, {"sales"})
    await world.release(await world.personal(anna), ODOO, {"accounting"})
    assert await _areas(world, anna) == {"sales"}
    # The switch "all departments" is no seat in one (R138).
    assert await _areas(world, boss) == frozenset()
    assert await _areas(world, both) == {"sales"}
    assert await _areas(world, uuid.uuid4()) == frozenset()
    await world.change(m.OrgMember, anna, deleted_at=in_days(0))
    assert await _areas(world, anna) == frozenset()


async def test_two_admins_saving_at_once_leave_one_set(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    for _ in range(5):
        await asyncio.gather(
            _set_department(world, anna, team, {"sales", "contacts"}),
            _set_department(world, anna, team, {"support", "accounting"}),
            _set_agent(world, anna, agent.id, {"sales"}, {team}),
            _set_agent(world, anna, agent.id, {"support"}, set(), conversations=True),
        )
        assert await _areas(world, anna) in ({"sales", "contacts"}, {"support", "accounting"})
        assert await _agent_rows(world, agent.id) in (
            {("sales", team, "department")},
            {("support", None, "conversation")},
        )


# ----------------------------------------------------------------------- agents


async def test_an_agent_release_replaces_the_old_one_and_is_audited(world: World) -> None:
    team, other = await world.team(), await world.team("Other")
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await _set_agent(world, anna, agent.id, {"sales"}, {team, other}, conversations=True)
    assert await _agent_rows(world, agent.id) == {
        ("sales", team, "department"),
        ("sales", other, "department"),
        ("sales", None, "conversation"),
    }
    await _set_agent(world, anna, agent.id, {"support", "contacts"}, {other})
    assert await _agent_rows(world, agent.id) == {
        ("support", other, "department"),
        ("contacts", other, "department"),
    }
    await _set_agent(world, anna, agent.id, set(), set())
    assert await _agent_rows(world, agent.id) == set()
    first, second, third = await _audit(world, "data_rights.agent_changed")
    nothing: dict[str, Any] = {"areas": [], "department_ids": [], "conversations": False}
    assert first.resource["agent_id"] == str(agent.id)
    assert first.resource["tool_key"] == ODOO
    assert first.resource["before"] == nothing
    assert first.resource["after"] == {
        "areas": ["sales"],
        "department_ids": sorted([str(team), str(other)]),
        "conversations": True,
    }
    assert second.resource["before"] == first.resource["after"]
    assert second.resource["after"] == {
        "areas": ["contacts", "support"],
        "department_ids": [str(other)],
        "conversations": False,
    }
    assert third.resource["after"] == nothing
    assert second.actor_id == anna


async def test_an_agent_can_be_released_with_everything_on_any_system(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await world.system(custom(world.tenant))
    for tool_key in (ODOO, "billing"):
        await _set_agent(world, anna, agent.id, {"all"}, {team}, tool_key=tool_key)
    with pytest.raises(ValueError, match="does not declare"):
        await _set_agent(world, anna, agent.id, {"secret"}, {team})
    with pytest.raises(ValueError, match="does not declare"):
        await _set_agent(world, anna, agent.id, {"sales"}, {team}, tool_key="billing")


async def test_an_agent_release_names_its_audience(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    with pytest.raises(ValueError, match="who"):
        await _set_agent(world, anna, agent.id, {"sales"}, set())


async def test_only_a_live_agent_of_the_organisation_is_released(world: World) -> None:
    team = await world.team()
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    gone = await world.agent(team, deleted_at=in_days(-1))
    other = World(world.app_session)
    foreign = await other.agent(await other.team())
    for agent_id in (gone.id, foreign.id, uuid.uuid4()):
        with pytest.raises(ValueError, match="no such agent"):
            await _set_agent(world, anna, agent_id, {"sales"}, {team})


@pytest.mark.parametrize("audience", ["department", "conversation", "everyone"])
async def test_the_database_refuses_a_mismatched_audience(world: World, audience: str) -> None:
    team = await world.team()
    agent = await world.agent(team)
    with pytest.raises(IntegrityError):
        async with world.app_session(world.tenant) as db:
            db.add(
                m.AgentDataRelease(
                    tenant_id=world.tenant,
                    agent_id=agent.id,
                    tool_key=ODOO,
                    area="sales",
                    audience=audience,
                    department_id=team if audience != "department" else None,
                )
            )
            await db.flush()


async def test_the_database_refuses_the_same_release_twice(world: World) -> None:
    team = await world.team()
    agent = await world.agent(team)
    await world.release(team, ODOO, {"sales"})
    await world.release_agent(agent, ODOO, {"sales"}, None)
    with pytest.raises(IntegrityError):
        await world.release(team, ODOO, {"sales"})
    with pytest.raises(IntegrityError):
        await world.release_agent(agent, ODOO, {"sales"}, None)


# ---------------------------------------------------------- one name, two systems


@pytest.mark.parametrize("second", ["by_hand", "capa"])
async def test_a_name_two_systems_share_takes_no_release(world: World, second: str) -> None:
    team = await world.team()
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(custom(world.tenant, ODOO))
    await world.system(custom(world.tenant, ODOO) if second == "by_hand" else odoo(world.tenant))
    with pytest.raises(ValueError, match="more than one system"):
        await _set_department(world, anna, team, {"all"})
    with pytest.raises(ValueError, match="more than one system"):
        await _set_agent(world, anna, agent.id, {"all"}, {team})
    # Withdrawing is always possible.
    await world.release(team, ODOO, {"all", "sales"})
    await world.release_agent(agent, ODOO, {"all"}, team)
    with pytest.raises(ValueError, match="more than one system"):
        await _set_department(world, anna, team, {"all"})
    for _ in range(2):
        await _set_department(world, anna, team, set())
        await _set_agent(world, anna, agent.id, set(), set())
    assert await _areas(world, anna) == frozenset()
    assert await _agent_rows(world, agent.id) == set()


async def test_the_rows_of_one_capa_take_a_release(world: World) -> None:
    team, other = await world.team(), await world.team("Other")
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    for department in (None, team, other):
        row = odoo(world.tenant)
        row.department_id = department
        await world.system(row)
    await _set_department(world, anna, team, {"sales"})
    await _set_agent(world, anna, agent.id, {"all"}, {team})
    assert await _areas(world, anna) == {"sales"}


async def test_a_stored_agent_release_can_be_saved_after_a_department_is_archived(
    world: World,
) -> None:
    team, gone = await world.team(), await world.team("Gone")
    agent = await world.agent(team)
    anna = await world.person("anna", team)
    await world.system(odoo(world.tenant))
    await _set_agent(world, anna, agent.id, {"sales"}, {team, gone})
    await world.change(m.Department, gone, deleted_at=in_days(0))
    await _set_agent(world, anna, agent.id, {"sales"}, {team, gone})
    assert await _agent_rows(world, agent.id) == {("sales", team, "department")}
    last = (await _audit(world, "data_rights.agent_changed"))[-1]
    assert last.resource["after"]["department_ids"] == [str(team)]
    foreign = World(world.app_session)
    for unknown in (
        uuid.uuid4(),
        await foreign.team(),
        await foreign.team("Gone", deleted_at=in_days(0)),
        await world.personal(anna),
    ):
        with pytest.raises(ValueError, match="no such department"):
            await _set_agent(world, anna, agent.id, {"sales"}, {team, unknown})
    # Nobody is left to answer: nothing is released.
    await _set_agent(world, anna, agent.id, {"sales"}, {gone})
    assert await _agent_rows(world, agent.id) == set()
