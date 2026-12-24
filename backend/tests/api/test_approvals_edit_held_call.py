"""Edit, then send: a person rewrites a held message before approving it.

Only the text of the message may change -- never who it goes to or which
record it touches -- and the run resumes approving the edited call while the
call as held stays refused, so whatever the agent sends next is either the
person's text or asked again.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.runtime.approval_resume import Decisions, HeldCall, call_signature, rejection_text
from oc8.runtime.states import RunState
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

HELD = {"id": "INBOX:1:7", "to": ["anna@acme.de"], "subject": "Re: Anfrage", "body": "Hallo"}


def _token(tenant: uuid.UUID) -> str:
    return get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")


async def _held(db: AsyncSession, tenant: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    dept = m.Department(tenant_id=tenant, name="Mail", frame={})
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Mia",
        status="running",
        narrowing={},
        definition={},
        presentation={},
    )
    db.add(agent)
    await db.flush()
    task = m.Task(
        tenant_id=tenant,
        department_id=dept.id,
        assigned_agent_id=agent.id,
        title="Antworte",
        state="waiting_for_approval",
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state=RunState.WAITING_FOR_APPROVAL.value,
        context={"task": "Antworte"},
    )
    db.add(run)
    await db.flush()
    ar = m.ApprovalRequest(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        department_id=dept.id,
        action_type="tool_send",
        status="pending",
        title="Mia wants to call mail_reply",
        detail="send with approval",
        payload={"tool": "mail_reply", "arguments": HELD, "run_id": str(run.id)},
    )
    db.add(ar)
    await db.flush()
    return ar.id, run.id


async def _decide(tenant: uuid.UUID, approval_id: uuid.UUID, **body: Any) -> tuple[int, Any]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(
                f"/api/v1/approvals/{approval_id}/decision",
                json=body,
                headers={"Authorization": f"Bearer {_token(tenant)}"},
            )
            return r.status_code, (r.json() if r.content else {})


async def test_an_edited_message_is_what_the_run_may_send(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        approval_id, run_id = await _held(db, tenant)
    edited = {**HELD, "body": "Hallo Anna, gern!", "subject": "Re: Anfrage oc8"}

    code, body = await _decide(tenant, approval_id, decision="approve", arguments=edited)
    assert code == 200, body
    assert body["status"] == "approved" and body["resumed"] is True
    assert body["editedArguments"] == edited
    assert body["toolArguments"] == HELD, "the card keeps what was held"

    async with app_session(tenant) as db:
        run = await db.get(m.AgentRun, run_id)
        assert run is not None and run.state == RunState.QUEUED.value
        decisions = Decisions(run.context)
        # The edited call is approved, once; the call as held is refused and
        # tells the model the edited one.
        assert decisions.approved(HeldCall(call_signature("mail_reply", edited), alone=True))
        held = HeldCall(call_signature("mail_reply", HELD), alone=True)
        assert decisions.get(held) == "reject"
        told = rejection_text(decisions.entry(held))
        assert "Hallo Anna, gern!" in told and "do NOT run this version" in told


@pytest.mark.parametrize(
    "change",
    [
        {"to": ["x@evil.test"]},  # who it goes to
        {"id": "INBOX:1:8"},  # which record it answers
        {"bcc": ["x@evil.test"]},  # an argument the held call did not have
        {"body": {"html": "<p>x</p>"}},  # a text that is no longer a text
    ],
)
async def test_an_edit_may_change_only_the_text(
    app_session: AppSessionFactory, change: dict[str, Any]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        approval_id, _ = await _held(db, tenant)

    code, _ = await _decide(tenant, approval_id, decision="approve", arguments={**HELD, **change})
    assert code == 422

    async with app_session(tenant) as db:
        ar = await db.get(m.ApprovalRequest, approval_id)
        assert ar is not None and ar.status == "pending", "a refused edit decides nothing"


async def test_an_edit_is_never_a_rule_nor_a_rejection(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        approval_id, _ = await _held(db, tenant)
    edited = {**HELD, "body": "anders"}

    code, _ = await _decide(
        tenant, approval_id, decision="approve", arguments=edited, alwaysAllow=True
    )
    assert code == 400
    code, _ = await _decide(tenant, approval_id, decision="reject", arguments=edited)
    assert code == 422
