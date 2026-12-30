""" "Immer erlauben" on an agent's held write over HTTP: whoever may edit the
agent is offered, and gets, a rule on the agent; an approver who may not
gets nothing on a department's card (a personal approval answers only a
person's own card)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.auth import get_identity_provider
from oc8.authz.scope import subject_uuid_for
from oc8.guardrails.card_rule import card_rule_id
from oc8.guardrails.model import parse_guardrails
from oc8.main import create_app
from tests.conftest import AppSessionFactory

MAIL = {"enabled": True, "read": True, "modify": True}
NOT_ELIGIBLE = "always allow covers only your own write-tier approval"


def _h(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


async def _seed(app_session: AppSessionFactory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A department with an agent that has `email` (basic vorsichtig) and an
    approver seat for `ap`. Returns (tenant, department, agent)."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Support", frame={"tools": {"email": MAIL}})
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            narrowing={"tools": {"email": MAIL}},
            definition={"oc8_agent": 1},
            guardrails={"schema_version": 1, "basic": "vorsichtig", "rules": []},
        )
        approver = m.OrgMember(tenant_id=tenant, subject="ap", subject_uuid=subject_uuid_for("ap"))
        db.add_all(
            [
                agent,
                approver,
                m.McpConnection(
                    tenant_id=tenant, name="email", server_url="", transport="stdio", config={}
                ),
            ]
        )
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=approver.id,
                department_id=dept.id,
                seat_role="dept_approver",
            )
        )
        await db.flush()
        await publish_version(db, agent, origin="system")
        return tenant, dept.id, agent.id


async def _card(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    dept: uuid.UUID,
    agent_id: uuid.UUID,
    *,
    source: str = "basic",
) -> uuid.UUID:
    """The department's card for the agent's held `mail_draft`."""
    async with app_session(tenant) as db:
        conn = (
            await db.execute(select(m.McpConnection).where(m.McpConnection.name == "email"))
        ).scalar_one()
        payload: dict[str, Any] = {
            "tool": "mail_draft",
            "arguments": {"to": "x@kunde.de"},
            "risk_tier": "write",
            "connection_id": str(conn.id),
            "guardrail": {
                "source": source,
                "rule_id": None,
                "state": "approval",
                "connection": "email",
                "tool": "mail_draft",
            },
        }
        row = m.ApprovalRequest(
            tenant_id=tenant,
            agent_id=agent_id,
            department_id=dept,
            action_type="tool_send",
            title="Nora wants to call mail_draft",
            status="pending",
            payload=payload,
        )
        db.add(row)
        await db.flush()
        return row.id


async def _decide(
    c: AsyncClient, card: uuid.UUID, headers: dict[str, str], *, as_rule: bool = True
) -> Any:
    body: dict[str, Any] = {"decision": "approve", "alwaysAllow": True}
    if as_rule:
        body["asRule"] = True
    with patch("oc8.runtime.intake.publish_run"):
        return await c.post(f"/api/v1/approvals/{card}/decision", json=body, headers=headers)


async def _offer(c: AsyncClient, card: uuid.UUID, headers: dict[str, str]) -> dict[str, Any]:
    r = await c.get("/api/v1/approvals", headers=headers)
    assert r.status_code == 200, r.text
    (dto,) = [a for a in r.json() if a["id"] == str(card)]
    return {k: dto[k] for k in ("alwaysAllowOffered", "alwaysAllowAsRule")}


async def test_an_editor_is_offered_and_gets_the_agents_rule(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept, agent_id = await _seed(app_session)
    card = await _card(app_session, tenant, dept, agent_id)
    admin = _h(tenant, "admin", "org_admin")
    async with _http() as c:
        assert await _offer(c, card, admin) == {
            "alwaysAllowOffered": True,
            "alwaysAllowAsRule": True,
        }
        r = await _decide(c, card, admin)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    assert r.json()["rulePending"] is False
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        rules = parse_guardrails(agent.guardrails, strict=False).rules
        assert [(r.id, r.origin) for r in rules] == [
            (card_rule_id("email", "mail_draft"), "approval_card")
        ]
        version = await db.get(m.AgentVersion, agent.current_version_id)
        assert version is not None and version.version_no == 2


async def test_a_non_editor_is_not_offered_a_rule_on_a_department_card(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept, agent_id = await _seed(app_session)
    card = await _card(app_session, tenant, dept, agent_id)
    approver = _h(tenant, "ap", "member")
    async with _http() as c:
        assert await _offer(c, card, approver) == {
            "alwaysAllowOffered": False,
            "alwaysAllowAsRule": False,
        }
        r = await _decide(c, card, approver)
    assert r.status_code == 400 and r.json()["detail"] == NOT_ELIGIBLE
    async with app_session(tenant) as db:
        row = await db.get(m.ApprovalRequest, card)
        assert row is not None and row.status == "pending"
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.guardrails["rules"] == []


async def test_no_rule_from_a_card_a_condition_raised(app_session: AppSessionFactory) -> None:
    tenant, dept, agent_id = await _seed(app_session)
    card = await _card(app_session, tenant, dept, agent_id, source="condition")
    admin = _h(tenant, "admin", "org_admin")
    async with _http() as c:
        assert await _offer(c, card, admin) == {
            "alwaysAllowOffered": False,
            "alwaysAllowAsRule": False,
        }
        r = await _decide(c, card, admin)
    assert r.status_code == 400


async def test_without_the_flag_an_editor_gets_no_agent_rule(
    app_session: AppSessionFactory,
) -> None:
    """The rule path is explicit (`asRule`): a client that does not ask for
    it never adds a rule to the agent. On a department's card there is no
    personal approval either, so it is refused before deciding."""
    tenant, dept, agent_id = await _seed(app_session)
    card = await _card(app_session, tenant, dept, agent_id)
    admin = _h(tenant, "admin", "org_admin")
    async with _http() as c:
        r = await _decide(c, card, admin, as_rule=False)
    assert r.status_code == 400 and r.json()["detail"] == NOT_ELIGIBLE
    async with app_session(tenant) as db:
        row = await db.get(m.ApprovalRequest, card)
        assert row is not None and row.status == "pending"
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.guardrails["rules"] == []


async def test_an_editor_on_their_own_card_gets_a_personal_approval_without_the_flag(
    app_session: AppSessionFactory,
) -> None:
    tenant, dept, agent_id = await _seed(app_session)
    card = await _card(app_session, tenant, dept, agent_id)
    admin = _h(tenant, "admin", "org_admin")
    async with _http() as c:
        # Mints the admin's member row.
        assert (await c.get("/api/v1/approvals", headers=admin)).status_code == 200
    async with app_session(tenant) as db:
        member_id = (
            await db.execute(select(m.OrgMember.id).where(m.OrgMember.subject == "admin"))
        ).scalar_one()
        row = await db.get(m.ApprovalRequest, card)
        assert row is not None
        row.department_id = None
        row.payload = {
            **row.payload,
            # On the organisation's login: on their own one each change asks them.
            "direct_access": {
                "member_id": str(member_id),
                "decider": "member",
                "account": "organisation",
            },
        }
    async with _http() as c:
        r = await _decide(c, card, admin, as_rule=False)
        assert r.status_code == 200, r.text
        assert r.json()["rulePending"] is None
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None and agent.guardrails["rules"] == []
        (personal,) = (await db.execute(select(m.ToolAllowRule))).scalars().all()
        assert personal.member_id == member_id and personal.tool_key == "mail_draft"
    # The same editor with the flag gets the visible rule.
    card2 = await _card(app_session, tenant, dept, agent_id)
    async with _http() as c:
        r = await _decide(c, card2, admin)
    assert r.status_code == 200, r.text
    assert r.json()["rulePending"] is False
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert [x["origin"] for x in agent.guardrails["rules"]] == ["approval_card"]
