"""What the audit log tells an administrator of a colleague's always-allow rule: that there is
one, for which tool, and that it answered. Not the web host they had asked Oscar to read."""

from __future__ import annotations

import uuid

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.approvals.allow_rules import auto_decide_by_rules, create_rule_from_approval, revoke_rule
from oc8.auth import get_identity_provider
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


@pytest.mark.parametrize("card_is_there", [True, False])
async def test_an_administrator_is_not_told_the_host(
    app_session: AppSessionFactory, card_is_there: bool
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        first_run = await _parked(db, office)
        first = await _card(db, office, first_run, connection_id=None, source="web_access")
        first.payload = {**first.payload, "tool": "fetch_url", "scope": HOST}
        await db.flush()
        await decide_approval(
            db, first, decision="approve", tenant_id=tenant, actor=await _anna(db, office)
        )
        rule = await create_rule_from_approval(db, approval=first, member_id=office.member_id)
        first_run.state = "done"
        run = await _parked(db, office)
        again = await _card(db, office, run, connection_id=None, source="web_access")
        again.payload = {**again.payload, "tool": "fetch_url", "scope": HOST}
        await db.flush()
        await auto_decide_by_rules(db, run=run)
        assert again.status == "approved"
        await revoke_rule(db, rule_id=rule.id, member_id=office.member_id)
        await flush_audit(db)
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
        assert (resource["rule_id"], resource["tool_key"]) == (str(rule.id), "fetch_url")
        assert event["actorId"] == str(office.member_id)


async def test_the_member_reads_the_host_of_their_own_rule(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        run = await _parked(db, office)
        card = await _card(db, office, run, connection_id=None, source="web_access")
        card.payload = {**card.payload, "tool": "fetch_url", "scope": HOST}
        await db.flush()
        await decide_approval(
            db, card, decision="approve", tenant_id=tenant, actor=await _anna(db, office)
        )
        await create_rule_from_approval(db, approval=card, member_id=office.member_id)
    events, _ = await _read(office, office.subject, "org_admin")
    (created,) = [e for e in events if e["action"] == "approval.allow_rule_created"]
    resource = created["resource"]
    assert isinstance(resource, dict) and resource["scope"] == HOST
