"""The solution card's routes: read and apply (owner only), and the flow draft
the editor opens (owner only, `flow:manage`). All expire with the proposal."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import Principal, get_identity_provider
from oc8.copilot.models import CopilotProposal
from oc8.copilot.solutions import create_solution_proposal
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.copilot.builder_helpers import BuilderOffice, builder_office

pytestmark = pytest.mark.asyncio


def _headers(tenant: uuid.UUID, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


def _payload(office: BuilderOffice) -> dict[str, Any]:
    return {
        "summary": "Angebote aus Anfragen",
        "rationale": "Zwei Schritte mit Freigabe.",
        "departments": [{"key": "sales", "name": "Vertrieb"}],
        "agents": [
            {
                "key": "writer",
                "department": "newdept:sales",
                "operations": [
                    {
                        "type": "agent.create",
                        "ref": "$new",
                        "name": "Angebotsschreiber",
                        "roleTitle": "Angebote",
                        "mission": "Schreibt Angebote.",
                    }
                ],
            }
        ],
        "flow": {
            "spec": {
                "id": f"angebote-{uuid.uuid4().hex[:8]}",
                "version": "1.0.0",
                "trigger": {
                    "event": "deal.opened",
                    "from_department_id": str(office.department_id),
                },
                "stages": [
                    {
                        "id": "draft",
                        "kind": "agent",
                        "agent": {
                            "agent_id": "new:writer",
                            "instruction": "Schreibe ein Angebot für {{customer}}",
                            "result_fields": [{"name": "amount", "type": "number"}],
                        },
                    }
                ],
            },
            "layout": {"draft": {"x": 0, "y": 0}},
        },
    }


async def _seed(
    app_session: AppSessionFactory, *, now: dt.datetime | None = None
) -> tuple[BuilderOffice, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await builder_office(db, tenant)
        member = await db.get(m.OrgMember, office.admin.member_id)
        assert member is not None
        proposal = await create_solution_proposal(
            db,
            principal=Principal(subject="admin", tenant_id=tenant, role="org_admin"),
            member=member,
            session_id=office.admin.session_id,
            payload=_payload(office),
            now=now or dt.datetime.now(tz=dt.UTC),
        )
        return office, proposal.id


async def test_the_owner_reads_applies_and_opens_the_flow_draft(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    lead = _headers(office.tenant, "lead")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200, card.text
        body = card.json()
        assert body["status"] == "draft" and body["mayApply"] is True
        assert body["summary"] == "Angebote aus Anfragen"
        parts = {p["key"]: p for p in body["parts"]}
        assert set(parts) == {"sales", "writer", "flow"}
        assert parts["writer"]["title"] == "Angebotsschreiber"
        assert parts["writer"]["newDepartment"] == "sales"
        assert parts["flow"]["dependsOn"] == ["writer"]
        assert body["flowDraftId"] is None

        # Anybody else: the solution does not exist.
        assert (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=lead)).status_code == 404
        assert (
            await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=lead, json={})
        ).status_code == 404
        # No draft before apply.
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)).status_code == 404

        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
        body = applied.json()
        assert body["status"] == "applied"
        assert set(body["created"]["agents"]) == {"writer"}
        assert body["skipped"] == []
        assert body["flowDraftId"] == str(pid)
        agent_id = body["created"]["agents"]["writer"]

        draft = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert draft.status_code == 200, draft.text
        got = draft.json()
        assert got["spec"]["stages"][0]["agent"]["agent_id"] == agent_id
        assert got["layout"] == {"draft": {"x": 0, "y": 0}}
        assert "new:" not in json.dumps(got)
        # The editor's draft needs flow:manage, and is the owner's alone.
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=lead)).status_code == 403
        other = _headers(office.tenant, "other-admin", "org_admin")
        assert (await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=other)).status_code == 404
        assert (await c.get(f"/api/v1/copilot/solutions/{pid}", headers=other)).status_code == 404

        again = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert again.status_code == 409
        assert again.json()["detail"]["error"] == "solution:already_applied"


async def test_an_unknown_part_is_refused_with_issues(app_session: AppSessionFactory) -> None:
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        refused = await c.post(
            f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={"include": ["nope"]}
        )
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["error"] == "solution:unknown_part"
        assert detail["issues"][0]["part"] == "nope"


async def test_an_expired_solution_reads_as_expired_and_does_not_apply(
    app_session: AppSessionFactory,
) -> None:
    office, pid = await _seed(app_session, now=dt.datetime.now(tz=dt.UTC) - dt.timedelta(days=8))
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        card = await c.get(f"/api/v1/copilot/solutions/{pid}", headers=admin)
        assert card.status_code == 200
        assert card.json()["status"] == "expired" and card.json()["mayApply"] is False
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 409
        assert applied.json()["detail"]["error"] == "solution:expired"


async def test_the_flow_draft_expires_with_its_solution(app_session: AppSessionFactory) -> None:
    office, pid = await _seed(app_session)
    admin = _headers(office.tenant, "admin", "org_admin")
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        applied = await c.post(f"/api/v1/copilot/solutions/{pid}/apply", headers=admin, json={})
        assert applied.status_code == 200, applied.text
    async with app_session(office.tenant) as db:
        proposal = await db.get(CopilotProposal, pid)
        assert proposal is not None
        proposal.expires_at = dt.datetime.now(tz=dt.UTC) - dt.timedelta(minutes=1)
    async with LifespanManager(app), _client(app) as c:
        gone = await c.get(f"/api/v1/copilot/flow-drafts/{pid}", headers=admin)
        assert gone.status_code == 410, gone.text
