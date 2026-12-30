"""`PUT /agents/{id}/narrowing` takes the assignment only (which connections,
which login); guardrails live in the rules. `PUT /departments/{id}/tools`
takes no guardrail fields on a shared department, whose frame is dormant
for guardrails; a personal department's frame stays the admin's to edit."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.departments.personal import ENABLED_KEY, FRAME_KEY, get_or_create_personal_department
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.departments.owned import connection_row

pytestmark = pytest.mark.asyncio

OPEN = {"enabled": True, "read": True, "modify": True}


def _h(tenant: uuid.UUID, subject: str = "admin", role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _seed(app_session: AppSessionFactory, frame: dict[str, Any]) -> tuple[uuid.UUID, ...]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame=frame)
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            narrowing={},
            definition={},
            guardrails={"schema_version": 1, "basic": "ausgewogen", "rules": []},
        )
        db.add(agent)
        await db.flush()
        return tenant, dept.id, agent.id


@pytest.mark.parametrize(
    "entry",
    [
        {**OPEN, "read": False},
        {**OPEN, "modify": False},
        {**OPEN, "only": ["mail_read"]},
        {**OPEN, "approval_eur": 100},
        {**OPEN, "approval_actions": ["modify"]},
        {**OPEN, "limits": [{"tools": ["mail_send"], "max": 3, "per": "day"}]},
        {
            **OPEN,
            "conditions": [{"attribute": "x", "datatype": "number", "operator": ">", "value": 1}],
        },
    ],
)
async def test_narrowing_put_refuses_guardrail_fields(
    app_session: AppSessionFactory, entry: dict[str, Any]
) -> None:
    tenant, _dept, agent_id = await _seed(app_session, {"tools": {"mail": OPEN}})
    async with _http() as c:
        resp = await c.put(
            f"/api/v1/agents/{agent_id}/narrowing",
            json={"narrowing": {"tools": {"mail": entry}}},
            headers=_h(tenant),
        )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["error"] == "guardrails_moved"
    assert resp.json()["detail"]["violations"][0]["tool"] == "mail"


async def test_narrowing_put_stores_the_assignment(app_session: AppSessionFactory) -> None:
    tenant, _dept, agent_id = await _seed(
        app_session, {"tools": {"mail": OPEN, "odoo": {"enabled": False}}}
    )
    login = await connection_row(app_session, tenant, "mail")
    narrowing = {
        "tools": {
            "mail": {"enabled": True, "connection_id": login, "only": None, "approval_actions": []},
            "crm": {"enabled": False},
        },
        "memory": {"department": ["read"]},
    }
    async with _http() as c:
        resp = await c.put(
            f"/api/v1/agents/{agent_id}/narrowing",
            json={"narrowing": narrowing},
            headers=_h(tenant),
        )
        assert resp.status_code == 200, resp.text
        off = await c.put(
            f"/api/v1/agents/{agent_id}/narrowing",
            json={"narrowing": {"tools": {"odoo": OPEN}}},
            headers=_h(tenant),
        )
        assert off.status_code == 422
        assert off.json()["detail"]["error"] == "narrowing_exceeds_frame"
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.narrowing == {
            "tools": {
                "mail": {**OPEN, "connection_id": login},
                "crm": {"enabled": False, "read": True, "modify": True},
            },
            "memory": {"department": ["read"]},
        }


def _tools(**entries: dict[str, Any]) -> dict[str, Any]:
    return {"tools": entries}


async def test_department_tools_refuse_guardrail_fields_on_shared_department(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id, _agent = await _seed(app_session, {"tools": {}})
    async with _http() as c:
        refused = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail={**OPEN, "approvalEur": 50}),
            headers=_h(tenant),
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["error"] == "guardrails_live_on_agents"
        assert refused.json()["detail"]["violations"] == [
            {"tool": "mail", "fields": ["approval_eur"]}
        ]
        ok = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail=OPEN, odoo={"enabled": False}),
            headers=_h(tenant),
        )
        assert ok.status_code == 200, ok.text


async def test_personal_department_frame_still_editable(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        db.add(
            m.Organization(
                id=tenant,
                slug=f"t{tenant.hex[:8]}",
                name="T",
                tier="standard",
                region="eu",
                settings={ENABLED_KEY: True, FRAME_KEY: {"mail": OPEN}},
            )
        )
        member = m.OrgMember(tenant_id=tenant, subject="ada", subject_uuid=subject_uuid_for("ada"))
        db.add(member)
        await db.flush()
        dept = await get_or_create_personal_department(db, member=member)
        dept_id = dept.id
    async with _http() as c:
        resp = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail={**OPEN, "modify": False, "approvalActions": ["read"]}),
            headers=_h(tenant),
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["tools"]["mail"]["approval_actions"] == ["read"]


#: A shared frame written before the rules: its limits are dormant, but a
#: template-hired agent without rules still reads them through
#: `legacy.guardrails_of`, and new hires are seeded from them.
DORMANT = {
    "enabled": True,
    "read": True,
    "modify": False,
    "approval_actions": ["mail_send"],
    "limits": [{"tools": ["mail_send"], "max": 3, "per": "day"}],
}


async def test_shared_department_keeps_unchanged_dormant_limits_on_toggle(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id, _agent = await _seed(app_session, {"tools": {"mail": DORMANT}})
    async with _http() as c:
        # Switching it off (and back on) sends the stored limits unchanged.
        for enabled in (False, True):
            ok = await c.put(
                f"/api/v1/departments/{dept_id}/tools",
                json=_tools(mail={**DORMANT, "enabled": enabled}),
                headers=_h(tenant),
            )
            assert ok.status_code == 200, ok.text
            stored = ok.json()["tools"]["mail"]
            assert stored["enabled"] is enabled
            assert stored["modify"] is False
            assert stored["approval_actions"] == ["mail_send"]
            assert stored["limits"] == [{"tools": ["mail_send"], "max": 3, "per": "day"}]
        # A changed limit is still refused.
        refused = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail={**DORMANT, "approval_actions": ["mail_reply"]}),
            headers=_h(tenant),
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["violations"] == [
            {"tool": "mail", "fields": ["approval_actions"]}
        ]
        # A limit on a tool that had none is refused too.
        new = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail=DORMANT, odoo={**OPEN, "modify": False}),
            headers=_h(tenant),
        )
        assert new.status_code == 422, new.text
        assert new.json()["detail"]["violations"] == [{"tool": "odoo", "fields": ["modify"]}]


async def test_shared_department_drops_dormant_limits_only_when_asked(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id, _agent = await _seed(app_session, {"tools": {"mail": DORMANT}})
    async with _http() as c:
        cleared = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail=OPEN),
            headers=_h(tenant),
        )
    assert cleared.status_code == 200, cleared.text
    stored = cleared.json()["tools"]["mail"]
    assert stored["modify"] is True
    assert stored["approval_eur"] is None
    assert stored["approval_actions"] == []
    assert stored["limits"] == []


async def test_a_disabled_entry_takes_no_new_limit_on_a_shared_department(
    app_session: AppSessionFactory,
) -> None:
    """Disable with a new limit, then enable "unchanged": both steps refused."""
    tenant, dept_id, _agent = await _seed(app_session, {"tools": {"mail": OPEN}})
    async with _http() as c:
        sneaked = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(mail={**OPEN, "enabled": False, "modify": False}),
            headers=_h(tenant),
        )
    assert sneaked.status_code == 422, sneaked.text
    assert sneaked.json()["detail"]["violations"] == [{"tool": "mail", "fields": ["modify"]}]


#: A frame entry as the shipped templates wrote it before `modify` existed:
#: `write`/`send`, which `ToolPolicy.from_json` does not read (modify off).
UNTYPED = {"enabled": True, "read": True, "write": True, "send": True}


async def test_an_untyped_template_entry_reads_back_as_the_runtime_reads_it(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept_id, _agent = await _seed(app_session, {"tools": {"odoo": UNTYPED}})
    async with _http() as c:
        got = await c.get(f"/api/v1/departments/{dept_id}/tools", headers=_h(tenant))
        assert got.status_code == 200, got.text
        entry = got.json()["tools"]["odoo"]
        # No key the write side refuses; nothing looser than the runtime reads.
        assert "write" not in entry and "send" not in entry
        assert entry.get("modify", False) is False
        # So the connections list can send it back with only `enabled` changed.
        ok = await c.put(
            f"/api/v1/departments/{dept_id}/tools",
            json=_tools(odoo={**entry, "enabled": False}),
            headers=_h(tenant),
        )
    assert ok.status_code == 200, ok.text
