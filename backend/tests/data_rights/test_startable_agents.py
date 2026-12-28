"""`GET /agents/startable`: whoever is in the list can be started, and nobody else but Oscar,
whom one asks by another way."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from tests.data_rights.interrogation.trying import world  # noqa: F401
from tests.data_rights.interrogation.world import Org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("shipped_capas", "redis_url")]


async def _agents(o: Org) -> dict[str, uuid.UUID]:
    """Of every kind the start of a run tells apart."""
    async with o.db() as db:
        own = {"frame": {"closed": True}, "kind": "personal"}
        annas = m.Department(
            tenant_id=o.tenant, name="Anna", owner_member_id=o.people["anna"], **own
        )
        bens = m.Department(tenant_id=o.tenant, name="Ben", owner_member_id=o.people["ben"], **own)
        db.add_all([annas, bens])
        await db.flush()
        for who, team in (("anna", annas), ("ben", bens)):
            seat = {
                "member_id": o.people[who],
                "department_id": team.id,
                "seat_role": "dept_approver",
            }
            db.add(m.OrgMemberDepartment(tenant_id=o.tenant, **seat))
    await o.agent("Pia", annas.id, mission="What Anna wants")
    await o.agent("Bob", bens.id)
    hiring = await o.agent("Hiring", o.sales)
    gone = await o.agent("Gone", o.sales)
    paused = await o.agent("Paused", o.sales)
    async with o.db() as db:
        (await db.get_one(m.Agent, hiring.id)).status = "pending_approval"
        (await db.get_one(m.Agent, gone.id)).deleted_at = dt.datetime.now(dt.UTC)
        (await db.get_one(m.Agent, paused.id)).status = "paused"
        role = m.Role(tenant_id=o.tenant, name="starter", kind="human")
        viewer = m.Role(tenant_id=o.tenant, name="looker", kind="human")
        db.add_all([role, viewer])
        await db.flush()
        db.add(m.RolePermission(tenant_id=o.tenant, role_id=role.id, permission="run:start"))
        # Dora starts agents where she has a seat, and nowhere else.
        (await db.get_one(m.OrgMember, o.people["dora"])).role_id = role.id
        (await db.get_one(m.OrgMember, o.people["mara"])).role_id = viewer.id
        rows = await db.execute(select(m.Agent.name, m.Agent.id))
        return dict(rows.tuples().all())


@pytest.mark.parametrize("who", ["ben", "dora", "adam", "anna"])
async def test_the_list_is_exactly_what_can_be_started(world: Org, who: str) -> None:  # noqa: F811
    agents = await _agents(world)
    listed = (await world.get(who, "/agents/startable")).json()
    can: set[str] = set()
    for name, agent_id in agents.items():
        r = await world.client.post(
            f"/api/v1/agents/{agent_id}/run", headers=world.token(who), json={"task": "x"}
        )
        assert r.status_code in (200, 404, 409), r.text
        if r.status_code == 200:
            can.add(name)
    assert {one["name"] for one in listed} == can - {world.oscar.name}
    assert who != "adam" or world.oscar.name in can
    assert "Nora" in can and not can & {"Gone", "Hiring"}
    assert ("Pia" in can) is (who == "anna") and ("Bob" in can) is (who == "ben")
    if who == "dora":
        assert "Finn" not in can


async def test_an_entry_says_who_it_is_and_no_more(world: Org) -> None:  # noqa: F811
    agents = await _agents(world)
    listed: list[dict[str, Any]] = (await world.get("anna", "/agents/startable")).json()
    [pia] = [one for one in listed if one["name"] == "Pia"]
    assert pia == {
        "id": str(agents["Pia"]),
        "name": "Pia",
        "roleTitle": "",
        "status": "running",
        "departmentId": pia["departmentId"],
        "departmentName": "Anna",
        # She has no role stored here, so none starts while she is away.
        "byWatch": False,
    }
    names = [one["name"] for one in listed]
    assert names == sorted(names, key=str.lower)


async def test_who_may_start_nothing_gets_no_list(world: Org) -> None:  # noqa: F811
    await _agents(world)
    await world.get("mara", "/agents/startable", status=403)
