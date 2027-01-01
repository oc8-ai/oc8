"""The card's routes: read, "Anlegen", "Zur Freigabe senden". Owner-only
writes; the approver reads once the proposal is in their queue (Ruling A4)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.approvals.content import mark_behind, withheld_from
from oc8.auth import get_identity_provider
from oc8.authz.authority import authority_for_member, tenant_wide_read
from oc8.authz.permissions import DEPARTMENT, SEAT_APPROVER, SEAT_VIEWER, VIEW, perm
from oc8.authz.scope import scope_for_member
from oc8.channels.dispatch import BLOCKED_WAITS, WAITS, _may_not_read
from oc8.channels.replies import classification_of_card
from oc8.chat.turn_context import NOTICE_PREFIX
from oc8.connections.blocked import set_blocked_systems
from oc8.copilot.builder import create_builder_proposal
from oc8.copilot.models import CopilotProposal
from oc8.data_rights.touched import system_key
from oc8.edition.runtime import RuntimeComposition
from oc8.main import create_app
from oc8.runtime.supervision_hook import NOOP_SUPERVISION_RUN_HOOK
from oc8.world.own import OWN_MARK
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import (
    BuilderOffice,
    builder_office,
    copilot_run,
    invoice_checker_ops,
)
from tests.copilot.helpers import copilot_seat

pytestmark = pytest.mark.asyncio

_NAME = "Rechnungsprüfer"


def _headers(tenant: uuid.UUID, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _seed(
    app_session: AppSessionFactory,
    owner: Literal["admin", "employee"],
    *,
    now: dt.datetime | None = None,
) -> tuple[BuilderOffice, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        seat = office.admin if owner == "admin" else office.employee
        member = await db.get(m.OrgMember, seat.member_id)
        assert member is not None
        role = "org_admin" if owner == "admin" else "member"
        scope = await scope_for_member(db, member, token_role=role)
        authority = await authority_for_member(db, member, token_role=role)
        proposal = await create_builder_proposal(
            db,
            tenant_id=tenant,
            member=member,
            scope=scope,
            tenant_wide=tenant_wide_read(authority, perm(DEPARTMENT, VIEW)),
            session_id=seat.session_id,
            operations=invoice_checker_ops(office),
            now=now or dt.datetime.now(tz=dt.UTC),
        )
        return office, proposal.id


async def _agents_named(db: AsyncSession, name: str = _NAME) -> int:
    return int(
        (
            await db.execute(select(func.count()).select_from(m.Agent).where(m.Agent.name == name))
        ).scalar_one()
    )


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _send(c: AsyncClient, pid: uuid.UUID, headers: dict[str, str]) -> Response:
    """ "Zur Freigabe senden", as the card does it: what it shows now."""
    url = f"/api/v1/copilot/builder/{pid}"
    shown = (await c.get(url, headers=headers)).json()
    return await c.post(f"{url}/request", headers=headers, json={"revision": shown.get("revision")})


async def test_the_owner_with_agent_manage_creates_the_agent_once(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "admin")
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/builder/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        body = card.json()
        assert body["mayCreate"] is True and body["status"] == "draft"
        assert body["readOnly"] is False
        assert body["name"] == _NAME and body["departmentName"] == "Buchhaltung"
        assert body["mission"].startswith("Prüft jeden Morgen")
        assert body["model"]["label"] == "stub"
        assert body["skills"][0]["label"] == "Rechnungen prüfen"
        assert body["triggers"][0]["cronExpression"] == "0 7 * * 1-5"

        applied = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=admin)
        assert applied.status_code == 200, applied.text
        assert applied.json()["status"] == "applied"
        assert applied.json()["agent"]["name"] == _NAME
        assert applied.json()["mayCreate"] is False

        # A second "Anlegen" (double click, second tab) creates nothing.
        again = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=admin)
        assert again.status_code == 409
        assert again.json()["detail"] == "agent_builder:already_applied"
    async with app_session(office.tenant) as db:
        assert await _agents_named(db) == 1


async def test_an_employee_requests_instead_and_the_lead_reads_it(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "employee")
    emp = _headers(office.tenant, "emp")
    lead = _headers(office.tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = (await c.get(f"/api/v1/copilot/builder/{pid}", headers=emp)).json()
        assert card["mayCreate"] is False and card["mayRequest"] is True

        refused = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=emp)
        assert refused.status_code == 403

        hidden = await c.get(f"/api/v1/copilot/builder/{pid}", headers=lead)
        assert hidden.status_code == 404, "a draft is the owner's alone"
        not_theirs = await c.post(f"/api/v1/copilot/builder/{pid}/request", headers=lead)
        assert not_theirs.status_code == 404

        requested = await _send(c, pid, emp)
        assert requested.status_code == 200, requested.text
        assert requested.json()["status"] == "awaiting_approval"
        assert requested.json()["mayRequest"] is False

        twice = await _send(c, pid, emp)
        assert twice.status_code == 409
        assert twice.json()["detail"] == "agent_builder:not_open"

        read = await c.get(f"/api/v1/copilot/builder/{pid}", headers=lead)
        assert read.status_code == 200
        assert read.json()["readOnly"] is True and read.json()["mayCreate"] is False
        assert read.json()["mayRequest"] is False
        assert read.json()["mission"].startswith("Prüft jeden Morgen")
        lead_apply = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=lead)
        assert lead_apply.status_code == 404, "the approver applies through the approval"

        approvals = (await c.get("/api/v1/approvals?status=pending", headers=lead)).json()
        mine = [a for a in approvals if a.get("proposalId") == str(pid)]
        assert mine and mine[0]["actionType"] == "copilot.agent_builder"


@pytest.mark.parametrize("body", [None, {}, {"revision": 7}])
async def test_only_what_was_shown_is_sent(
    app_session: AppSessionFactory, body: dict[str, int] | None
) -> None:
    """An older page, which says nothing of what it showed, did not show all of it."""
    office, pid = await _seed(app_session, "employee")
    emp = _headers(office.tenant, "emp")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        refused = await c.post(f"{url}/request", headers=emp, json=body)
        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"] == "agent_builder:changed"
        now = (await c.get(url, headers=emp)).json()
        assert now["status"] == "draft" and now["mayRequest"] is True
        lead = _headers(office.tenant, "lead")
        assert (await c.get(url, headers=lead)).status_code == 404
        assert (await _send(c, pid, emp)).status_code == 200


async def test_a_draft_replaced_meanwhile_is_not_sent(app_session: AppSessionFactory) -> None:
    office, pid = await _seed(app_session, "employee")
    emp = _headers(office.tenant, "emp")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        shown = (await c.get(url, headers=emp)).json()
        async with app_session(office.tenant) as db:
            member = await db.get_one(m.OrgMember, office.employee.member_id)
            await create_builder_proposal(
                db,
                tenant_id=office.tenant,
                member=member,
                scope=await scope_for_member(db, member, token_role="member"),
                tenant_wide=False,
                session_id=office.employee.session_id,
                operations=invoice_checker_ops(office, name="Mahner"),
                now=dt.datetime.now(tz=dt.UTC),
            )
        sent = await c.post(f"{url}/request", headers=emp, json={"revision": shown.get("revision")})
        assert sent.status_code == 409 and sent.json()["detail"] == "agent_builder:not_open"
        assert (await c.get(url, headers=emp)).json()["status"] == "superseded"
        waiting = (await c.get("/api/v1/approvals?status=pending", headers=emp)).json()
        assert [a for a in waiting if a.get("proposalId")] == []


async def test_who_decides_reads_what_was_sent_whatever_oscar_had_read(
    app_session: AppSessionFactory,
) -> None:
    """O84: also where the run that worded it read the sender's own appointments or mails.
    On a phone, and for a model, the card counts as what that run read."""
    office, pid = await _seed(app_session, "employee")
    async with app_session(office.tenant) as db:
        own = OWN_MARK(office.employee.member_id)
        run, _ = await copilot_run(
            db, office, seat=office.employee, role="member", data_areas=[own]
        )
        (await db.get_one(CopilotProposal, pid)).run_id = run.id
        viewer = await copilot_seat(db, office.tenant, "viewer")
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                department_id=office.department_id,
                member_id=viewer.member_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    emp, lead = _headers(office.tenant, "emp"), _headers(office.tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        assert (await _send(c, pid, emp)).status_code == 200

        async def card(status: str, who: dict[str, str] = lead) -> dict[str, Any]:
            found = (await c.get(f"/api/v1/approvals?status={status}", headers=who)).json()
            return next(a for a in found if a["actionType"] == "copilot.agent_builder")

        waits = await card("pending")
        assert not waits["contentHidden"] and not waits["partWithheld"]
        assert waits["title"] == f"Create agent: {_NAME}" and waits["proposalId"] == str(pid)
        looks_on = _headers(office.tenant, "viewer")
        assert (await card("pending", looks_on))["contentHidden"], "who does not decide it"
        async with app_session(office.tenant) as db:
            row = await db.get_one(m.ApprovalRequest, uuid.UUID(waits["id"]))
            assert await withheld_from(db, [row], member_id=office.lead.member_id) == {row.id}
            assert await classification_of_card(db, row) == "confidential"
            assert OWN_MARK(office.employee.member_id) in (await mark_behind(db, [row])).entries
        yes = await c.post(
            f"/api/v1/approvals/{waits['id']}/decision", headers=lead, json={"decision": "approve"}
        )
        assert yes.status_code == 200, yes.text
        assert not (await card("approved"))["contentHidden"]
        assert (await card("approved", looks_on))["contentHidden"]


async def _worded_from(
    app_session: AppSessionFactory, office: BuilderOffice, pid: uuid.UUID, *, blocked: bool
) -> None:
    """The proposal is worded from what the employee's own login read in "zz_unknown"."""
    async with app_session(office.tenant) as db:
        db.add(m.Organization(id=office.tenant, name="ACME", slug=f"t-{office.tenant.hex[:12]}"))
        conn = m.McpConnection(
            tenant_id=office.tenant,
            name="zz_unknown",
            transport="streamable_http",
            server_url="https://zz.example/mcp",
            config={},
        )
        db.add(conn)
        await db.flush()
        read = f"{system_key(conn)}:member:{office.employee.member_id}"
        run, _ = await copilot_run(
            db, office, seat=office.employee, role="member", data_areas=[read]
        )
        (await db.get_one(CopilotProposal, pid)).run_id = run.id
    if blocked:
        await _block(app_session, office)


async def _block(
    app_session: AppSessionFactory, office: BuilderOffice, *, ends: bool = False
) -> None:
    async with app_session(office.tenant) as db:
        names = [] if ends else ["zz_unknown"]
        await set_blocked_systems(db, tenant_id=office.tenant, tool_keys=names)


async def test_nobody_reads_or_approves_what_came_from_a_system_blocked_since(
    app_session: AppSessionFactory,
) -> None:
    """O91: a block means nobody, also where its person sent the words off themselves (O84)."""
    office, pid = await _seed(app_session, "employee")
    await _worded_from(app_session, office, pid, blocked=False)
    emp, lead = _headers(office.tenant, "emp"), _headers(office.tenant, "lead")
    admin = _headers(office.tenant, office.admin.subject, "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        assert (await _send(c, pid, emp)).status_code == 200

        async def card(status: str, who: dict[str, str]) -> dict[str, Any]:
            found = (await c.get(f"/api/v1/approvals?status={status}", headers=who)).json()
            return next(a for a in found if a["actionType"] == "copilot.agent_builder")

        async def hidden(status: str) -> None:
            for who in (lead, admin):
                shown = await card(status, who)
                assert shown["contentHidden"] and shown["hiddenBecause"] == "blocked"
                assert shown["title"] == shown["detail"] == "" and not shown.get("proposalId")
                # Who decides it is asked still, and can only say no.
                assert shown["partWithheld"] is (status == "pending")
            bell = await c.get("/api/v1/notifications", headers=lead)
            assert [n["title"]["en"] for n in bell.json()["items"]] == ["New approval"]
            for who in (emp, lead, admin):
                read = await c.get(url, headers=who)
                assert read.status_code == 200 and read.json()["hiddenBecause"] == "blocked"
                assert _NAME not in read.text and "jeden Morgen" not in read.text
                assert not read.json()["mayCreate"] and not read.json()["mayRequest"]

        async def whole(status: str) -> None:
            for who in (lead, admin):
                shown = await card(status, who)
                assert not shown["contentHidden"] and shown["hiddenBecause"] is None
                assert _NAME in shown["title"]
            for who in (emp, lead, admin):
                assert (await c.get(url, headers=who)).json()["mission"].startswith("Prüft")

        await whole("pending")
        decide = f"/api/v1/approvals/{(await card('pending', lead))['id']}/decision"
        await _block(app_session, office)
        await hidden("pending")
        for who in (lead, admin):
            refused = await c.post(decide, headers=who, json={"decision": "approve"})
            assert refused.status_code == 409, refused.text
            assert refused.json()["detail"] == "agent_builder:system_blocked"
        await hidden("pending")

        await _block(app_session, office, ends=True)
        await whole("pending")
        yes = await c.post(decide, headers=lead, json={"decision": "approve"})
        assert yes.status_code == 200, yes.text
        await whole("approved")
        await _block(app_session, office)
        await hidden("approved")


async def test_a_request_from_a_blocked_system_can_be_rejected(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "employee")
    await _worded_from(app_session, office, pid, blocked=False)
    emp, lead = _headers(office.tenant, "emp"), _headers(office.tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        assert (await _send(c, pid, emp)).status_code == 200
        await _block(app_session, office)
        found = (await c.get("/api/v1/approvals?status=pending", headers=lead)).json()
        [waits] = [a for a in found if a["actionType"] == "copilot.agent_builder"]
        no = await c.post(
            f"/api/v1/approvals/{waits['id']}/decision",
            headers=lead,
            json={"decision": "reject", "reason": "gesperrt"},
        )
        assert no.status_code == 200, no.text
        assert no.json()["title"] == "" and no.json()["hiddenBecause"] == "blocked"
        assert (await c.get(f"/api/v1/copilot/builder/{pid}", headers=emp)).json()["status"] == (
            "rejected"
        )


@pytest.mark.parametrize("owner", ["admin", "employee"])
async def test_a_draft_from_a_blocked_system_is_neither_sent_nor_applied(
    app_session: AppSessionFactory, owner: Literal["admin", "employee"]
) -> None:
    office, pid = await _seed(app_session, owner)
    await _worded_from(app_session, office, pid, blocked=True)
    seat = office.admin if owner == "admin" else office.employee
    who = _headers(office.tenant, seat.subject, "org_admin" if owner == "admin" else "member")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        refused = [await _send(c, pid, who), await c.post(f"{url}/apply", headers=who)]
        assert [r.status_code for r in refused] == [409, 409]
        assert {r.json()["detail"] for r in refused} == {"agent_builder:system_blocked"}
        await _block(app_session, office, ends=True)
        card = (await c.get(url, headers=who)).json()
        assert card["status"] == "draft" and card["refusal"] is None and card["name"] == _NAME


async def test_a_messenger_says_why_a_request_from_a_blocked_system_is_not_shown(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "employee")
    await _worded_from(app_session, office, pid, blocked=False)
    emp = _headers(office.tenant, "emp")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        assert (await _send(c, pid, emp)).status_code == 200
    lead = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=office.lead.member_id)
    sender = m.ApprovalChannelBinding(id=uuid.uuid4(), member_id=office.employee.member_id)
    for blocked in (False, True):
        if blocked:
            await _block(app_session, office)
        async with app_session(office.tenant) as db:
            row = await db.scalar(
                select(m.ApprovalRequest).where(
                    m.ApprovalRequest.action_type == "copilot.agent_builder"
                )
            )
            assert row is not None
            unread = await _may_not_read(db, row, [lead, sender])
            assert unread == ({lead.id: BLOCKED_WAITS, sender.id: WAITS} if blocked else {})
            row.status = "approved"
            unread = await _may_not_read(db, row, [lead, sender])
            assert set(unread) == ({lead.id, sender.id} if blocked else {lead.id})
            row.status = "pending"


async def test_a_department_viewer_reads_a_request_without_its_mission(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "employee")
    async with app_session(office.tenant) as db:
        viewer = await copilot_seat(db, office.tenant, "viewer")
        await copilot_seat(db, office.tenant, "outsider")
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                member_id=viewer.member_id,
                department_id=office.department_id,
                seat_role=SEAT_VIEWER,
                agent_manage=False,
            )
        )
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        draft = await c.get(url, headers=_headers(office.tenant, "viewer"))
        assert draft.status_code == 404, "viewers never see a draft"
        sent = await _send(c, pid, _headers(office.tenant, "emp"))
        assert sent.status_code == 200, sent.text

        read = await c.get(url, headers=_headers(office.tenant, "viewer"))
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["readOnly"] is True and body["name"] == _NAME
        assert body["mission"] == "", "the mission is the owner's and the approver's"
        assert body["triggers"][0]["taskText"] == ""

        elsewhere = await c.get(url, headers=_headers(office.tenant, "outsider"))
        assert elsewhere.status_code == 404, "no view of the department, no card"


async def test_an_approver_through_tenant_wide_agent_manage_reads_the_mission(
    app_session: AppSessionFactory,
) -> None:
    """The approver whose right to create agents comes from tenant-wide
    agent:manage (a dept_manager), not the seat's toggle, decides the request
    and so reads what they decide on: the mission and the trigger's task."""
    office, pid = await _seed(app_session, "employee")
    async with app_session(office.tenant) as db:
        boss = await copilot_seat(db, office.tenant, "boss", with_role=False)
        db.add(
            m.OrgMemberDepartment(
                tenant_id=office.tenant,
                member_id=boss.member_id,
                department_id=office.department_id,
                seat_role=SEAT_APPROVER,
                agent_manage=False,
            )
        )
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{pid}"
        sent = await _send(c, pid, _headers(office.tenant, "emp"))
        assert sent.status_code == 200, sent.text
        read = await c.get(url, headers=_headers(office.tenant, "boss", "dept_manager"))
        assert read.status_code == 200, read.text
        body = read.json()
        assert body["readOnly"] is True
        assert body["mission"].startswith("Prüft jeden Morgen")
        assert body["triggers"][0]["taskText"] == "Prüfe die offenen Rechnungen."


async def test_nobody_an_edition_names_a_reader_touches_the_card(
    app_session: AppSessionFactory,
) -> None:
    """A chat with Oscar has no readers (`oc8.copilot.privacy`), whoever an
    edition names; the card in it stays its owner's."""
    office, pid = await _seed(app_session, "employee")
    async with app_session(office.tenant) as db:
        reader = await copilot_seat(db, office.tenant, "reader")

    async def readers(_db: AsyncSession, session: m.ChatSession) -> list[uuid.UUID]:
        return [reader.member_id] if session.id == office.employee.session_id else []

    app = create_app(
        runtime_composition=RuntimeComposition(NOOP_SUPERVISION_RUN_HOOK, extra_readers=readers)
    )
    h = _headers(office.tenant, "reader", "org_admin")
    async with LifespanManager(app), _client(app) as c:
        chat = await c.get(f"/api/v1/chat/sessions/{office.employee.session_id}", headers=h)
        assert chat.status_code == 404, chat.text
        url = f"/api/v1/copilot/builder/{pid}"
        assert (await c.get(url, headers=h)).status_code == 404
        assert (await c.post(f"{url}/apply", headers=h)).status_code == 404
        assert (await c.post(f"{url}/request", headers=h)).status_code == 404
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None and proposal.status == "draft"
        assert await _agents_named(db) == 0


async def test_an_approval_whose_apply_is_refused_answers_409_and_stays_pending(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "employee")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        sent = await _send(c, pid, _headers(office.tenant, "emp"))
        assert sent.status_code == 200, sent.text
        async with app_session(office.tenant) as db:
            # A colleague took the name meanwhile.
            db.add(m.Agent(tenant_id=office.tenant, department_id=office.department_id, name=_NAME))
            proposal = await db.get(CopilotProposal, pid)
            assert proposal is not None and proposal.result is not None
            approval_id = proposal.result["approvalId"]
        decided = await c.post(
            f"/api/v1/approvals/{approval_id}/decision",
            json={"decision": "approve"},
            headers=_headers(office.tenant, "lead"),
        )
        assert decided.status_code == 409, decided.text
        assert decided.json()["detail"] == "agent_builder:name_taken"
    async with app_session(office.tenant) as db:
        approval = await db.get(m.ApprovalRequest, uuid.UUID(approval_id))
        proposal = await db.get(CopilotProposal, pid)
        assert approval is not None and approval.status == "pending"
        assert proposal is not None and proposal.status == "awaiting_approval"
        assert await _agents_named(db) == 1, "only the colleague's"


async def test_an_expired_proposal_reads_as_expired_and_refuses_with_409(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, "admin", now=dt.datetime.now(tz=dt.UTC))
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None
        proposal.expires_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=1)
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/builder/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        assert card.json()["status"] == "expired" and card.json()["mayCreate"] is False
        applied = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=admin)
        assert applied.status_code == 409
        assert applied.json()["detail"] == "agent_builder:not_open"
        sent = await _send(c, pid, admin)
        assert sent.status_code == 409
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None and proposal.status == "expired", "the read persisted it"
        assert await _agents_named(db) == 0


async def test_an_unknown_proposal_is_not_found(app_session: AppSessionFactory) -> None:
    office, _pid = await _seed(app_session, "admin")
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/copilot/builder/{uuid.uuid4()}"
        assert (await c.get(url, headers=admin)).status_code == 404
        assert (await c.post(f"{url}/apply", headers=admin)).status_code == 404
        assert (await c.post(f"{url}/request", headers=admin)).status_code == 404


async def test_a_failed_step_says_why_and_tells_the_copilot_once(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A refused "Create": the card reads the failed step and its reason, and
    the Copilot gets exactly one oc8 notice turn in the chat (web door, Agent
    mode) -- clicking again with the same refusal starts no second one."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        session = await db.get(m.ChatSession, office.admin.session_id)
        assert session is not None
        session.mode = "agent"
        await db.flush()
    office, pid = await _seed_in(
        app_session,
        office,
        [
            *invoice_checker_ops(office)[:3],
            {
                "type": "trigger.create",
                "agentRef": "$new",
                "kind": "event",
                "taskText": "x",
                "eventSource": "nowhere",
                "eventType": "never",
            },
        ],
    )
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        for _click in range(2):
            refused = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=admin)
            assert refused.status_code == 422, refused.text
            assert refused.json()["detail"] == "agent_builder:step_failed"
        card = (await c.get(f"/api/v1/copilot/builder/{pid}", headers=admin)).json()
        assert card["refusal"] == "step_failed"
        assert card["failedStep"] == 3 and card["failedReason"] == "trigger_invalid"
    async with app_session(office.tenant) as db:
        assert await _agents_named(db) == 0
        notices = (
            (
                await db.execute(
                    select(m.ChatMessage).where(m.ChatMessage.session_id == office.admin.session_id)
                )
            )
            .scalars()
            .all()
        )
        assert [n.role for n in notices] == ["followup"], "one notice, not one per click"
        notice = notices[0]
        assert notice.content.startswith(NOTICE_PREFIX)
        assert "step 4 (create the schedule or event trigger)" in notice.content
        assert "code: trigger_invalid" in notice.content
        run = (await db.execute(select(m.AgentRun).where(m.AgentRun.source == "chat"))).scalar_one()
        assert run.context["door"] == "web", "the Copilot may propose again"
        assert run.context["chat_mode"] == "agent"
        assert run.context["notice"]["builder_proposal_id"] == str(pid)
        assert run.context["originating_operator"] == "admin"
        assert "oc8 (a notice from the system" in run.context["task"]


async def _seed_in(
    app_session: AppSessionFactory, office: BuilderOffice, ops: list[dict[str, object]]
) -> tuple[BuilderOffice, uuid.UUID]:
    """A proposal by the admin in an office that already exists."""
    async with app_session(office.tenant) as db:
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        scope = await scope_for_member(db, member, token_role="org_admin")
        authority = await authority_for_member(db, member, token_role="org_admin")
        proposal = await create_builder_proposal(
            db,
            tenant_id=office.tenant,
            member=member,
            scope=scope,
            tenant_wide=tenant_wide_read(authority, perm(DEPARTMENT, VIEW)),
            session_id=office.admin.session_id,
            operations=ops,
            now=dt.datetime.now(tz=dt.UTC),
        )
        return office, proposal.id


async def test_the_card_names_the_schedules_timezone_and_the_trigger_gets_it(
    app_session: AppSessionFactory,
) -> None:
    """A schedule proposed without a zone is read in the organisation's: the
    card says which, and the trigger it creates carries it."""
    office, pid = await _seed(app_session, "admin")
    async with app_session(office.tenant) as db:
        org = await db.get(m.Organization, office.tenant)
        if org is None:
            org = m.Organization(id=office.tenant, slug=f"t-{office.tenant.hex[:8]}", name="T")
            db.add(org)
        org.timezone = "Europe/Berlin"
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/builder/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        assert card.json()["triggers"][0]["timezone"] == "Europe/Berlin"
        applied = await c.post(f"/api/v1/copilot/builder/{pid}/apply", headers=admin)
        assert applied.status_code == 200, applied.text
        agent_id = uuid.UUID(applied.json()["agent"]["id"])
    async with app_session(office.tenant) as db:
        trigger = (
            await db.execute(select(m.Trigger).where(m.Trigger.agent_id == agent_id))
        ).scalar_one()
        assert trigger.timezone == "Europe/Berlin"
