from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.collab.handoff import create_handoff_type
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.conftest import AppSessionFactory
from tests.factories import flow_owner_department

pytestmark = pytest.mark.asyncio


def _token(tenant: uuid.UUID) -> str:
    return get_identity_provider().mint(tenant_id=tenant, subject="u", role="org_admin")


def _spec(from_dept: uuid.UUID, to_dept: uuid.UUID) -> dict[str, object]:
    return {
        "id": "flow-http",
        "version": "1.0.0",
        "trigger": {"event": "sales.deal.won", "from_department_id": str(from_dept)},
        "stages": [
            {
                "id": "kickoff",
                "handoff": {"type": "flowhttp.kickoff", "to_department_id": str(to_dept)},
            },
            {
                "id": "build",
                "after": "kickoff.completed",
                "handoff": {"type": "flowhttp.build", "to_department_id": str(to_dept)},
            },
        ],
    }


async def test_publish_start_and_advance_on_handoff_complete(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    from_dept, to_dept = await flow_owner_department(app_session, tenant), uuid.uuid4()
    async with app_session(tenant) as db:
        for name in ("flowhttp.kickoff", "flowhttp.build"):
            await create_handoff_type(
                db, tenant_id=tenant, name=name, payload_schema={"type": "object"}
            )

    app = create_app()
    headers = {"Authorization": f"Bearer {_token(tenant)}"}
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            pub = await client.post(
                "/api/v1/flows", json={"spec": _spec(from_dept, to_dept)}, headers=headers
            )
            assert pub.status_code == 201
            version_id = pub.json()["id"]

            started = await client.post(
                f"/api/v1/flow-versions/{version_id}/start",
                json={"context": {"customer": "Acme"}},
                headers=headers,
            )
            assert started.status_code == 201
            run_id = started.json()["id"]
            assert started.json()["currentStages"] == ["kickoff"]
            # A handoff stage says its gate: a gated one waits in My work.
            assert [st["gate"] for st in started.json()["stages"]] == ["auto", "auto"]

            # find the kickoff handoff the flow created
            async with app_session(tenant) as db:
                kickoff = (
                    await db.execute(
                        select(m.Handoff).where(m.Handoff.flow_run_id == uuid.UUID(run_id))
                    )
                ).scalar_one()
                kickoff_id = str(kickoff.id)

            # accept + complete it over HTTP -> flow advances to the build stage
            await client.post(f"/api/v1/handoffs/{kickoff_id}/accept", json={}, headers=headers)
            await client.post(f"/api/v1/handoffs/{kickoff_id}/complete", headers=headers)

            run = await client.get(f"/api/v1/flow-runs/{run_id}", headers=headers)
            assert run.status_code == 200
            assert run.json()["currentStages"] == ["build"]
            assert run.json()["status"] == "running"


async def test_publish_refuses_a_malformed_condition() -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    spec = _spec(uuid.uuid4(), uuid.uuid4())
    spec["id"] = f"flow-cond-{uuid.uuid4().hex[:6]}"
    spec["stages"][1]["condition"] = "$.budget_eur > $.limit"  # type: ignore[index]
    app = create_app()
    headers = {"Authorization": f"Bearer {_token(tenant)}"}
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            refused = await client.post("/api/v1/flows", json={"spec": spec}, headers=headers)
    assert refused.status_code == 400
    assert "condition '$.budget_eur > $.limit'" in refused.json()["detail"]
    assert "literal" in refused.json()["detail"]


async def test_run_stages_carry_their_title(app_session: AppSessionFactory) -> None:
    tenant = uuid.UUID(str(ACME_TENANT_ID))
    from_dept, to_dept = await flow_owner_department(app_session, tenant), uuid.uuid4()
    flow_id = f"flow-title-{uuid.uuid4().hex[:6]}"
    stages: list[dict[str, Any]] = _spec(from_dept, to_dept)["stages"]  # type: ignore[assignment]
    async with app_session(tenant) as db:
        for stage in stages:
            # Its own types, apart from the other tests' in the shared tenant.
            stage["handoff"]["type"] += f".{flow_id}"
            await create_handoff_type(
                db,
                tenant_id=tenant,
                name=stage["handoff"]["type"],
                payload_schema={"type": "object"},
            )
    stages[0]["title"] = "Projekt anstoßen"
    spec = {**_spec(from_dept, to_dept), "id": flow_id, "stages": stages}

    app = create_app()
    headers = {"Authorization": f"Bearer {_token(tenant)}"}
    async with LifespanManager(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            pub = await client.post("/api/v1/flows", json={"spec": spec}, headers=headers)
            assert pub.status_code == 201
            started = await client.post(
                f"/api/v1/flow-versions/{pub.json()['id']}/start",
                json={"context": {}},
                headers=headers,
            )
    assert started.status_code == 201
    # The titled stage shows its title; the untitled one has none.
    assert [st["title"] for st in started.json()["stages"]] == ["Projekt anstoßen", None]
