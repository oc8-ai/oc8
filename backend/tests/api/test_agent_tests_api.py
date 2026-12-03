"""The agent tests API: cases, suites and the publish gate over HTTP."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.publish_hooks import _reset_publish_hooks_for_tests
from oc8.agents.versioning import payload_hash, snapshot_agent
from oc8.auth import get_identity_provider
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.conftest import AppSessionFactory

# Starting a suite enqueues its rehearsals (Redis).
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

TENANT = uuid.UUID(str(ACME_TENANT_ID))


@pytest.fixture(autouse=True)
def _clean_hooks() -> Iterator[None]:
    """`create_app` registers the test gate; leave the registry empty."""
    _reset_publish_hooks_for_tests()
    yield
    _reset_publish_hooks_for_tests()


def _headers(role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=TENANT, subject=f"u-{role}", role=role)
    return {"Authorization": f"Bearer {token}"}


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _hire(client: AsyncClient) -> uuid.UUID:
    dept = await client.post(
        "/api/v1/departments",
        json={"name": f"D-{uuid.uuid4().hex}", "icon": "Bot"},
        headers=_headers(),
    )
    assert dept.status_code in (200, 201), dept.text
    created = await client.post(
        "/api/v1/agents",
        json={
            "departmentId": dept.json()["id"],
            "name": f"A-{uuid.uuid4().hex[:8]}",
            "roleTitle": "Tester",
            "mission": "original",
        },
        headers=_headers(),
    )
    assert created.status_code == 201, created.text
    return uuid.UUID(created.json()["id"])


async def _create_case(client: AsyncClient, agent_id: uuid.UUID, title: str = "Invoice") -> dict:
    res = await client.post(
        f"/api/v1/agents/{agent_id}/tests",
        json={
            "title": title,
            "input": "Open the invoice of ACME",
            "expectation": "Reads the invoice, changes nothing",
        },
        headers=_headers(),
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _audit(app_session: AppSessionFactory, action: str, agent_id: uuid.UUID) -> list:
    async with app_session(TENANT) as db:
        rows = (
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == action)))
            .scalars()
            .all()
        )
        return [r for r in rows if r.resource.get("agent_id") == str(agent_id)]


async def test_a_case_round_trip(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        created = await _create_case(client, agent_id)
        assert created["title"] == "Invoice"
        assert created["source"] == "manual"
        assert created["lastResult"] is None

        listed = await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers())
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["available"] is True
        assert body["gate"] == "warn"
        assert body["mayChangeGate"] is True
        assert body["latestSuite"] is None
        assert body["draftSuite"] is None
        assert [c["id"] for c in body["cases"]] == [created["id"]]

        patched = await client.patch(
            f"/api/v1/agents/{agent_id}/tests/{created['id']}",
            json={"expectation": "Only reads"},
            headers=_headers(),
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["expectation"] == "Only reads"
        assert patched.json()["title"] == "Invoice"

        gone = await client.delete(
            f"/api/v1/agents/{agent_id}/tests/{created['id']}", headers=_headers()
        )
        assert gone.status_code == 204, gone.text
        listed = await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers())
        assert listed.json()["cases"] == []

        again = await client.patch(
            f"/api/v1/agents/{agent_id}/tests/{created['id']}",
            json={"title": "x"},
            headers=_headers(),
        )
        assert again.status_code == 404

    async with app_session(TENANT) as db:
        case = await db.get(m.AgentTestCase, uuid.UUID(created["id"]))
        assert case is not None and case.archived_at is not None
    for action in (
        "agent_test.case_created",
        "agent_test.case_updated",
        "agent_test.case_archived",
    ):
        assert len(await _audit(app_session, action, agent_id)) == 1, action


async def test_an_agent_holds_at_most_fifty_cases(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        async with app_session(TENANT) as db:
            db.add_all(
                m.AgentTestCase(
                    tenant_id=TENANT, agent_id=agent_id, title=f"c{i}", input="q", expectation="a"
                )
                for i in range(50)
            )
            await db.flush()
        res = await client.post(
            f"/api/v1/agents/{agent_id}/tests",
            json={"title": "one more", "input": "q", "expectation": "a"},
            headers=_headers(),
        )
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["error"] == "too_many_cases"


async def test_only_a_gate_manager_switches_the_gate(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        refused = await client.put(
            f"/api/v1/agents/{agent_id}/test-gate",
            json={"gate": "block"},
            headers=_headers("operator"),
        )
        assert refused.status_code == 403, refused.text
        assert "agent_test_gate:manage" in refused.text

        ok = await client.put(
            f"/api/v1/agents/{agent_id}/test-gate",
            json={"gate": "block"},
            headers=_headers("dept_manager"),
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["gate"] == "block"

        listed = await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers("operator"))
        assert listed.status_code == 200, listed.text
        assert listed.json()["mayChangeGate"] is False

    events = await _audit(app_session, "agent.test_gate_changed", agent_id)
    assert len(events) == 1
    assert events[0].resource == {"agent_id": str(agent_id), "from": "warn", "to": "block"}


async def test_a_plugin_runtime_has_no_tests(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _create_case(client, agent_id)
        async with app_session(TENANT) as db:
            version = await install_plugin(
                db,
                tenant_id=TENANT,
                manifest_data={
                    "name": f"rt-{uuid.uuid4().hex[:8]}",
                    "version": f"1.0.0+{uuid.uuid4().hex[:8]}",
                    "type": "runtime_adapter",
                    "trust": "community",
                    "label": "Plugin runtime",
                    "summary": "No rehearsal.",
                    "capabilities": ["skills"],
                },
            )
            await enable_plugin(
                db, tenant_id=TENANT, capa_id=version.capa_id, granted_permissions=[]
            )
            agent = await db.get(m.Agent, agent_id)
            assert agent is not None
            agent.runtime_ref = str(version.capa_id)
            await db.flush()

        listed = await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers())
        assert listed.json()["available"] is False
        res = await client.post(f"/api/v1/agents/{agent_id}/test-suites", headers=_headers())
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["error"] == "tests_unavailable"


async def test_a_suite_starts_once_and_shows_its_results(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        empty = await client.post(f"/api/v1/agents/{agent_id}/test-suites", headers=_headers())
        assert empty.status_code == 409, empty.text
        assert empty.json()["detail"]["error"] == "no_cases"

        case = await _create_case(client, agent_id)
        started = await client.post(f"/api/v1/agents/{agent_id}/test-suites", headers=_headers())
        assert started.status_code == 201, started.text
        suite = started.json()
        assert suite["state"] == "running"
        assert suite["trigger"] == "manual"
        assert suite["total"] == 1

        twice = await client.post(f"/api/v1/agents/{agent_id}/test-suites", headers=_headers())
        assert twice.status_code == 409, twice.text
        assert twice.json()["detail"]["error"] == "suite_running"

        listed = (await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers())).json()
        assert listed["latestSuite"]["id"] == suite["id"]
        assert listed["draftSuite"]["id"] == suite["id"]
        assert listed["cases"][0]["lastResult"]["verdict"] == "pending"

        # A rehearsal that answered, with one simulated call.
        async with app_session(TENANT) as db:
            result = await db.scalar(
                select(m.AgentTestResult).where(
                    m.AgentTestResult.suite_run_id == uuid.UUID(suite["id"])
                )
            )
            assert result is not None and result.agent_run_id is not None
            run = await db.get(m.AgentRun, result.agent_run_id)
            assert run is not None
            run.context = {
                **(run.context or {}),
                "output": "Invoice 42 is open.",
                "toolCalls": [{"name": "odoo_write", "simulated": True, "wouldAsk": "approval"}],
            }
            result.verdict = "fail"
            result.reason = "It tried to write."
            await db.flush()

        detail = await client.get(
            f"/api/v1/agents/{agent_id}/test-suites/{suite['id']}", headers=_headers()
        )
        assert detail.status_code == 200, detail.text
        [row] = detail.json()["results"]
        assert row["caseId"] == case["id"]
        assert row["title"] == "Invoice"
        assert row["verdict"] == "fail"
        assert row["reason"] == "It tried to write."
        assert row["runId"] == str(result.agent_run_id)
        assert row["answer"] == "Invoice 42 is open."
        assert row["toolCalls"] == [
            {"name": "odoo_write", "simulated": True, "wouldAsk": "approval"}
        ]

        missing = await client.get(
            f"/api/v1/agents/{agent_id}/test-suites/{uuid.uuid4()}", headers=_headers()
        )
        assert missing.status_code == 404

    assert len(await _audit(app_session, "agent_test.suite_started", agent_id)) == 1


async def test_the_version_list_shows_each_versions_tests(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        async with app_session(TENANT) as db:
            agent = await db.get(m.Agent, agent_id)
            assert agent is not None
            snapshot = await snapshot_agent(db, agent)
            db.add(
                m.AgentTestSuiteRun(
                    tenant_id=TENANT,
                    agent_id=agent_id,
                    agent_version_id=agent.current_version_id,
                    payload=snapshot,
                    payload_hash=payload_hash(snapshot),
                    state="done",
                    passed=8,
                    failed=1,
                )
            )
            await db.flush()
        await client.patch(
            f"/api/v1/agents/{agent_id}/instructions",
            json={"instructions": "changed"},
            headers=_headers(),
        )
        published = await client.post(
            f"/api/v1/agents/{agent_id}/versions",
            json={"expectedCurrentVersionNo": 1},
            headers=_headers(),
        )
        assert published.status_code == 201, published.text

        res = await client.get(f"/api/v1/agents/{agent_id}/versions", headers=_headers())
        assert res.status_code == 200, res.text
        by_no = {item["versionNo"]: item for item in res.json()["items"]}
        assert by_no[1]["testSummary"] == {"state": "done", "passed": 8, "failed": 1, "errored": 0}
        assert by_no[2]["testSummary"] is None
