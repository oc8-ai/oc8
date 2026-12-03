"""The publish gate: a person's publish is checked against the draft's tests;
system publishes and rollbacks never are."""

from __future__ import annotations

import ast
import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

import oc8
from oc8 import models as m
from oc8.agents.publish_hooks import _reset_publish_hooks_for_tests
from oc8.agents.versioning import payload_hash, publish_version, snapshot_agent
from oc8.auth import get_identity_provider
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from oc8.realtime import emit
from tests.conftest import AppSessionFactory

# A suite queued after a publish enqueues its rehearsals (Redis).
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

TENANT = uuid.UUID(str(ACME_TENANT_ID))


@pytest.fixture(autouse=True)
def _clean_hooks() -> Iterator[None]:
    """`create_app` registers the gate; start and end with an empty registry
    so no other module sees a registration made here."""
    _reset_publish_hooks_for_tests()
    yield
    _reset_publish_hooks_for_tests()


def _headers() -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=TENANT, subject="u", role="org_admin")
    return {"Authorization": f"Bearer {token}"}


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _drain_after_commit() -> None:
    while emit._after_commit_tasks:
        await asyncio.gather(*list(emit._after_commit_tasks))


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


async def _edit(client: AsyncClient, agent_id: uuid.UUID, text: str) -> None:
    res = await client.patch(
        f"/api/v1/agents/{agent_id}/instructions",
        json={"instructions": text},
        headers=_headers(),
    )
    assert res.status_code == 200, res.text


async def _publish(client: AsyncClient, agent_id: uuid.UUID, current_no: int) -> object:
    return await client.post(
        f"/api/v1/agents/{agent_id}/versions",
        json={"expectedCurrentVersionNo": current_no},
        headers=_headers(),
    )


async def _arm(
    app_session: AppSessionFactory, agent_id: uuid.UUID, *, gate: str, cases: int = 1
) -> None:
    async with app_session(TENANT) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.test_gate = gate
        for i in range(cases):
            db.add(
                m.AgentTestCase(
                    tenant_id=TENANT,
                    agent_id=agent_id,
                    title=f"case {i}",
                    input=f"question {i}",
                    expectation=f"answers {i}",
                )
            )
        await db.flush()


async def _draft_suite(
    app_session: AppSessionFactory,
    agent_id: uuid.UUID,
    *,
    passed: int = 1,
    failed: int = 0,
    errored: int = 0,
) -> uuid.UUID:
    """A finished suite of the agent's current draft."""
    async with app_session(TENANT) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        snapshot = await snapshot_agent(db, agent)
        suite = m.AgentTestSuiteRun(
            tenant_id=TENANT,
            agent_id=agent_id,
            payload=snapshot,
            payload_hash=payload_hash(snapshot),
            trigger="manual",
            state="done",
            passed=passed,
            failed=failed,
            errored=errored,
        )
        db.add(suite)
        await db.flush()
        return suite.id


async def _suites(app_session: AppSessionFactory, agent_id: uuid.UUID) -> list[m.AgentTestSuiteRun]:
    async with app_session(TENANT) as db:
        return list(
            (
                await db.execute(
                    select(m.AgentTestSuiteRun).where(m.AgentTestSuiteRun.agent_id == agent_id)
                )
            )
            .scalars()
            .all()
        )


async def _version_count(app_session: AppSessionFactory, agent_id: uuid.UUID) -> int:
    async with app_session(TENANT) as db:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(m.AgentVersion)
                    .where(m.AgentVersion.agent_id == agent_id)
                )
            ).scalar_one()
        )


#: Every publish in oc8 and who it comes from. `_publish_or_refuse` passes its
#: own `origin` through; its callers are listed as well.
_EXPECTED_ORIGINS = {
    "agent/assistant.py": ["system", "system", "system"],
    "api/v1/agents_write.py": ["<origin>", "person", "person", "rollback", "system"],
    "capas/service.py": ["system", "system"],
    "copilot/builder.py": ["person"],
    "copilot/capabilities.py": ["person", "person"],
    "departments/frames.py": ["system"],
}


def _publish_calls() -> dict[str, list[str]]:
    """Per file, the `origin` of every `publish_version` / `_publish_or_refuse`
    call ("" when it names none)."""
    found: dict[str, list[str]] = {}
    root = Path(oc8.__file__).parent
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = node.func
            name = (
                callee.id
                if isinstance(callee, ast.Name)
                else callee.attr
                if isinstance(callee, ast.Attribute)
                else None
            )
            if name not in ("publish_version", "_publish_or_refuse"):
                continue
            origin = ""
            for kw in node.keywords:
                if kw.arg == "origin":
                    origin = (
                        str(kw.value.value)
                        if isinstance(kw.value, ast.Constant)
                        else f"<{ast.unparse(kw.value)}>"
                    )
            found.setdefault(str(path.relative_to(root)), []).append(origin)
    return {path: sorted(origins) for path, origins in found.items()}


async def test_every_publish_caller_names_its_origin() -> None:
    """A new publish path must say who publishes; only a person's is gated."""
    assert _publish_calls() == _EXPECTED_ORIGINS


async def test_block_refuses_an_untested_draft(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block")
        await _edit(client, agent_id, "changed")
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 422, res.text
        detail = res.json()["detail"]
        assert detail["error"] == "publish_hook_rejected"
        assert detail["hook"] == "agent_tests"
        await _drain_after_commit()
    assert await _version_count(app_session, agent_id) == 1
    assert await _suites(app_session, agent_id) == []


async def test_block_allows_a_draft_whose_suite_passed(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block")
        await _edit(client, agent_id, "changed")
        suite_id = await _draft_suite(app_session, agent_id, passed=1)
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 201, res.text
        await _drain_after_commit()
    suites = await _suites(app_session, agent_id)
    assert [s.id for s in suites] == [suite_id]
    async with app_session(TENANT) as db:
        version = await db.scalar(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent_id, m.AgentVersion.version_no == 2
            )
        )
        assert version is not None
    assert suites[0].agent_version_id == version.id


@pytest.mark.parametrize(("failed", "errored"), [(1, 0), (0, 1)])
async def test_block_treats_an_error_verdict_as_not_passed(
    app_session: AppSessionFactory, failed: int, errored: int
) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block", cases=2)
        await _edit(client, agent_id, "changed")
        await _draft_suite(app_session, agent_id, passed=1, failed=failed, errored=errored)
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["hook"] == "agent_tests"
        await _drain_after_commit()
    assert await _version_count(app_session, agent_id) == 1


async def test_warn_queues_a_suite_after_publish(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="warn")
        await _edit(client, agent_id, "changed")
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 201, res.text
        await _drain_after_commit()
    suites = await _suites(app_session, agent_id)
    assert len(suites) == 1
    suite = suites[0]
    assert suite.trigger == "publish"
    async with app_session(TENANT) as db:
        version = await db.scalar(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent_id, m.AgentVersion.version_no == 2
            )
        )
        assert version is not None
    assert suite.agent_version_id == version.id
    assert suite.payload_hash == version.payload_hash
    assert suite.started_by == version.published_by


async def test_warn_reuses_the_draft_suite(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="warn")
        await _edit(client, agent_id, "changed")
        suite_id = await _draft_suite(app_session, agent_id, passed=0, failed=1)
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 201, res.text
        await _drain_after_commit()
    suites = await _suites(app_session, agent_id)
    assert [s.id for s in suites] == [suite_id]
    assert suites[0].agent_version_id is not None


async def test_system_publishes_and_rollbacks_are_never_gated(
    app_session: AppSessionFactory,
) -> None:
    async with app_session(TENANT) as db:
        dept = m.Department(
            tenant_id=TENANT,
            name=f"D-{uuid.uuid4().hex}",
            frame={"tools": {"Odoo": {"enabled": False}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=TENANT,
            department_id=dept.id,
            name=f"A-{uuid.uuid4().hex[:8]}",
            narrowing={"tools": {"Odoo": {"enabled": False}}},
        )
        db.add(agent)
        await db.flush()
        await publish_version(db, agent, note="v1", origin="system")
        dept_id, agent_id = dept.id, agent.id
    await _arm(app_session, agent_id, gate="block")
    await _draft_suite(app_session, agent_id, passed=0, failed=1)

    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        cascaded = await client.put(
            f"/api/v1/departments/{dept_id}/tools",
            json={"tools": {"Odoo": {"enabled": True}}},
            headers=_headers(),
        )
        assert cascaded.status_code == 200, cascaded.text
        assert await _version_count(app_session, agent_id) == 2
        rolled = await client.post(
            f"/api/v1/agents/{agent_id}/versions/1/rollback", headers=_headers()
        )
        assert rolled.status_code == 201, rolled.text
        await _drain_after_commit()
    assert await _version_count(app_session, agent_id) == 3
    suites = await _suites(app_session, agent_id)
    assert len(suites) == 1 and suites[0].trigger == "manual"


async def test_no_cases_no_gate(app_session: AppSessionFactory) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block", cases=0)
        await _edit(client, agent_id, "changed")
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 201, res.text
        await _drain_after_commit()
    assert await _suites(app_session, agent_id) == []
