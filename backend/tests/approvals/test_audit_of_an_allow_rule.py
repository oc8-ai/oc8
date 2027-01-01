"""What the audit log tells an administrator of a colleague's always-allow rule: that there is
one, for which tool, and that it answered. Not the web host they had
asked Oscar, or an agent of their own, to read."""

from __future__ import annotations

import uuid

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.approvals.allow_rules import auto_decide_by_rules, create_rule_from_approval, revoke_rule
from oc8.audit import append_event
from oc8.auth import get_identity_provider
from oc8.authz.permissions import SEAT_APPROVER
from oc8.main import create_app
from tests.approvals.test_tool_allow_rules import _anna, _card, _parked
from tests.audit.helpers import flush_audit
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import DirectOffice, direct_office

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]
HOST = "jobs.konkurrent.example"
_EVENTS = {
    "approval.allow_rule_created",
    "approval.allow_rule_used",
    "approval.allow_rule_revoked",
}


async def _read(
    office: DirectOffice, subject: str, role: str
) -> tuple[list[dict[str, object]], str]:
    """The list, and it with both exports as text."""
    token = get_identity_provider().mint(tenant_id=office.tenant, subject=subject, role=role)
    app = create_app()
    async with (
        LifespanManager(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://t/api/v1",
            headers={"Authorization": f"Bearer {token}"},
        ) as http,
    ):
        listed = await http.get("/audit", params={"category": "approval"})
        said = [listed.text]
        for kind in ("csv", "jsonl"):
            said.append((await http.get("/audit/export", params={"format": kind})).text)
        said.append((await http.get("/activity")).text)
        events: list[dict[str, object]] = listed.json()["events"]
        return events, "\n".join(said)


async def _their_own_agent(db: AsyncSession, office: DirectOffice) -> uuid.UUID:
    """An agent in the member's personal department."""
    own = m.Department(
        tenant_id=office.tenant,
        name="Anna",
        frame={"closed": True},
        kind="personal",
        owner_member_id=office.member_id,
    )
    db.add(own)
    await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=office.tenant,
            member_id=office.member_id,
            department_id=own.id,
            seat_role=SEAT_APPROVER,
            agent_manage=True,
        )
    )
    agent = m.Agent(
        tenant_id=office.tenant,
        department_id=own.id,
        name="Pia",
        status="running",
        definition={},
        presentation={},
        narrowing={},
    )
    db.add(agent)
    await db.flush()
    return agent.id


async def _a_rule_from_its_start_to_its_end(
    db: AsyncSession, office: DirectOffice, *, personal: bool
) -> uuid.UUID:
    agent_id = await _their_own_agent(db, office) if personal else office.copilot_id

    async def asked() -> tuple[m.AgentRun, m.ApprovalRequest]:
        run = await _parked(db, office)
        card = await _card(db, office, run, connection_id=None, source="web_access")
        card.payload = {**card.payload, "tool": "fetch_url", "scope": HOST}
        run.agent_id = card.agent_id = agent_id
        await db.flush()
        return run, card

    first_run, first = await asked()
    await decide_approval(
        db, first, decision="approve", tenant_id=office.tenant, actor=await _anna(db, office)
    )
    rule = await create_rule_from_approval(db, approval=first, member_id=office.member_id)
    first_run.state = "done"
    run, again = await asked()
    await auto_decide_by_rules(db, run=run)
    assert again.status == "approved"
    await revoke_rule(db, rule_id=rule.id, member_id=office.member_id)
    await flush_audit(db)
    return rule.id


@pytest.mark.parametrize("personal", [False, True], ids=["oscar", "personal-agent"])
@pytest.mark.parametrize("card_is_there", [True, False], ids=["card", "no-card"])
async def test_an_administrator_is_not_told_the_host(
    app_session: AppSessionFactory, card_is_there: bool, personal: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        rule_id = await _a_rule_from_its_start_to_its_end(db, office, personal=personal)
        if not card_is_there:
            await db.execute(delete(m.ApprovalRequest))
        stored = list(await db.scalars(select(m.AuditEvent)))
        assert _EVENTS <= {e.action for e in stored}
        assert any((e.resource or {}).get("scope") == HOST for e in stored)

    events, said = await _read(office, "chef", "org_admin")
    of_rule = {str(e["action"]): e for e in events if e["action"] in _EVENTS}
    assert of_rule.keys() == _EVENTS
    assert HOST not in said
    for event in of_rule.values():
        resource = event["resource"]
        assert isinstance(resource, dict)
        assert (resource["rule_id"], resource["tool_key"]) == (str(rule_id), "fetch_url")
        assert event["actorId"] == str(office.member_id)


@pytest.mark.parametrize("personal", [False, True], ids=["oscar", "personal-agent"])
async def test_the_member_reads_the_host_of_their_own_rule(
    app_session: AppSessionFactory, personal: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await _a_rule_from_its_start_to_its_end(db, office, personal=personal)
    events, _ = await _read(office, office.subject, "org_admin")
    told = {
        str(e["action"]): e["resource"]["scope"]
        for e in events
        if isinstance(e["resource"], dict) and "scope" in e["resource"]
    }
    assert told == {"approval.allow_rule_created": HOST, "approval.allow_rule_used": HOST}


async def test_nor_what_the_member_called_a_test_of_their_agent(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    title = "Answers my divorce lawyer"
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await append_event(
            db,
            tenant_id=tenant,
            actor_type="operator",
            actor_id=None,
            category="approval",
            action="agent_test.case_created",
            resource={"agent_id": str(await _their_own_agent(db, office)), "title": title},
        )
    assert title not in (await _read(office, "chef", "org_admin"))[1]
    assert title in (await _read(office, office.subject, "org_admin"))[1]
