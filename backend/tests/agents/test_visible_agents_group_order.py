"""`visible_agents(group_by="departmentId")` orders for a person, not by id:
the caller's personal department first, the others by name, agents without a
department last -- inside the query, so every page continues one sequence."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from oc8 import models as m
from oc8.agents.repo import visible_agents
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


async def test_groups_order_personal_first_then_by_name_then_no_department(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        owner = m.OrgMember(
            tenant_id=tenant, subject="ada", subject_uuid=uuid.uuid4(), display_name="Ada"
        )
        db.add(owner)
        await db.flush()
        depts = {}
        for name in ("Vertrieb", "buchhaltung", "Einkauf"):
            d = m.Department(tenant_id=tenant, name=name, frame={})
            db.add(d)
            depts[name] = d
        mine = m.Department(
            tenant_id=tenant,
            name="Zzz mine",
            frame={"closed": True},
            kind="personal",
            owner_member_id=owner.id,
        )
        db.add(mine)
        await db.flush()
        by_dept = {**depts, "mine": mine}
        for key, d in by_dept.items():
            db.add(m.Agent(tenant_id=tenant, department_id=d.id, name=f"agent-{key}"))
        await db.flush()

        scope = cast(
            Any, SimpleNamespace(viewable=frozenset({mine.id, *(d.id for d in depts.values())}))
        )
        rows, total = await visible_agents(
            db, scope=scope, tenant_wide=True, group_by="departmentId", limit=50
        )

    assert total == 4
    assert [a.name for a in rows] == [
        "agent-mine",
        "agent-buchhaltung",
        "agent-Einkauf",
        "agent-Vertrieb",
    ]
