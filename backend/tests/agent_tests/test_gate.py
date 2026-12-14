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
                    input_by=uuid.uuid4(),
                    expectation_by=uuid.uuid4(),
                )
            )
        await db.flush()


async def _draft_suite(
    app_session: AppSessionFactory, agent_id: uuid.UUID, verdicts: tuple[str, ...]
) -> uuid.UUID:
    """A finished suite of the agent's current draft: one result per active
    case, in creation order, with `verdicts`."""
    async with app_session(TENANT) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        snapshot = await snapshot_agent(db, agent)
        cases = (
            (
                await db.execute(
                    select(m.AgentTestCase.id)
                    .where(m.AgentTestCase.agent_id == agent_id)
                    .order_by(m.AgentTestCase.created_at, m.AgentTestCase.id)
                )
            )
            .scalars()
            .all()
        )
        suite = m.AgentTestSuiteRun(
            tenant_id=TENANT,
            agent_id=agent_id,
            payload=snapshot,
            payload_hash=payload_hash(snapshot),
            trigger="manual",
            state="done",
            passed=verdicts.count("pass"),
            failed=verdicts.count("fail"),
            errored=verdicts.count("error"),
        )
        db.add(suite)
        await db.flush()
        db.add_all(
            m.AgentTestResult(tenant_id=TENANT, suite_run_id=suite.id, case_id=case, verdict=v)
            for case, v in zip(cases, verdicts, strict=True)
        )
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
    "agents/hire_copy.py": ["person"],
    "api/v1/agents_write.py": ["<origin>", "person", "person", "rollback", "system"],
    "capas/service.py": ["system", "system"],
    "copilot/builder.py": ["person"],
    "copilot/capabilities.py": ["person", "person"],
    "departments/frames.py": ["system"],
    "guardrails/card_rule.py": ["person"],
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
        suite_id = await _draft_suite(app_session, agent_id, ("pass",))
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


@pytest.mark.parametrize("verdict", ["fail", "error"])
async def test_block_treats_an_error_verdict_as_not_passed(
    app_session: AppSessionFactory, verdict: str
) -> None:
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block", cases=2)
        await _edit(client, agent_id, "changed")
        await _draft_suite(app_session, agent_id, ("pass", verdict))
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
        suite_id = await _draft_suite(app_session, agent_id, ("fail",))
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 201, res.text
        await _drain_after_commit()
    suites = await _suites(app_session, agent_id)
    assert [s.id for s in suites] == [suite_id]
    assert str(suites[0].agent_version_id) == res.json()["id"]


async def test_block_refuses_when_a_case_was_added_after_the_suite(
    app_session: AppSessionFactory,
) -> None:
    """Every case active now must have passed: one added since the suite ran
    was never run against this configuration."""
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate="block")
        await _edit(client, agent_id, "changed")
        await _draft_suite(app_session, agent_id, ("pass",))
        await _arm(app_session, agent_id, gate="block")
        res = await _publish(client, agent_id, 1)
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["reason"] == "This configuration has not been tested yet."
    assert await _version_count(app_session, agent_id) == 1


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
    await _draft_suite(app_session, agent_id, ("fail",))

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


async def _copilot_agent(app_session: AppSessionFactory, gate: str) -> uuid.UUID:
    """A published agent with one case, for a Copilot mission change."""
    async with app_session(TENANT) as db:
        dept = m.Department(tenant_id=TENANT, name=f"D-{uuid.uuid4().hex}", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=TENANT, department_id=dept.id, name=f"A-{uuid.uuid4().hex[:8]}")
        db.add(agent)
        await db.flush()
        await publish_version(db, agent, note="v1", origin="system")
        agent_id = agent.id
    await _arm(app_session, agent_id, gate=gate)
    return agent_id


async def _apply_copilot_mission(
    app_session: AppSessionFactory, agent_id: uuid.UUID, subject: str
) -> str:
    """Apply a Copilot mission change and COMMIT whatever the apply left, as
    the external MCP endpoint does with a rejected apply. Returns the
    proposal's status."""
    from oc8.auth import Principal
    from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal

    actor = Principal(subject=subject, tenant_id=TENANT, role="org_admin")
    async with app_session(TENANT) as db:
        proposal = await create_proposal(
            db,
            actor,
            [{"type": "agent.mission.set", "agentId": str(agent_id), "mission": "new"}],
        )
        try:
            await apply_proposal(db, proposal.id, actor)
        except ProposalRejected:
            pass
        return str(proposal.status)


async def test_a_copilot_change_is_refused_by_block_and_nothing_lands(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent_tests.gate import register_test_gate

    register_test_gate()
    agent_id = await _copilot_agent(app_session, "block")
    status = await _apply_copilot_mission(app_session, agent_id, f"op-{uuid.uuid4().hex[:8]}")
    assert status == "rejected"
    assert await _version_count(app_session, agent_id) == 1
    async with app_session(TENANT) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        assert agent.mission != "new"
        current = await db.get(m.AgentVersion, agent.current_version_id)
        assert current is not None and current.version_no == 1


async def test_a_copilot_change_in_warn_queues_a_suite_as_the_applying_member(
    app_session: AppSessionFactory,
) -> None:
    from oc8.agent_tests.gate import register_test_gate

    register_test_gate()
    agent_id = await _copilot_agent(app_session, "warn")
    subject = f"op-{uuid.uuid4().hex[:8]}"
    assert await _apply_copilot_mission(app_session, agent_id, subject) == "applied"
    await _drain_after_commit()
    async with app_session(TENANT) as db:
        member_id = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.subject == subject))
        version = await db.scalar(
            select(m.AgentVersion).where(
                m.AgentVersion.agent_id == agent_id, m.AgentVersion.version_no == 2
            )
        )
    assert member_id is not None and version is not None
    assert version.published_by == member_id
    suites = await _suites(app_session, agent_id)
    assert len(suites) == 1
    assert suites[0].trigger == "publish"
    assert suites[0].agent_version_id == version.id
    assert suites[0].started_by == member_id


@pytest.mark.parametrize(
    ("gate", "verdicts", "added_after", "reason"),
    [
        ("block", None, False, "This configuration has not been tested yet."),
        ("block", ("pass",), False, None),
        ("block", ("pass", "fail"), False, "1 of 2 tests did not pass."),
        ("block", ("pass",), True, "This configuration has not been tested yet."),
        ("warn", None, False, None),
    ],
    ids=["untested", "passed", "one failed", "case added since", "warn"],
)
async def test_the_tests_tab_shows_the_gates_own_decision(
    app_session: AppSessionFactory,
    gate: str,
    verdicts: tuple[str, ...] | None,
    added_after: bool,
    reason: str | None,
) -> None:
    """`publishAllowed` / `blockReason` on GET /agents/{id}/tests are the
    publish hook's own decision (`evaluate_block`) for the current draft, so
    the publish bar cannot say "go" where the publish is refused."""
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        await _arm(app_session, agent_id, gate=gate, cases=len(verdicts or ("x",)))
        await _edit(client, agent_id, "changed")
        if verdicts is not None:
            await _draft_suite(app_session, agent_id, verdicts)
        if added_after:
            await _arm(app_session, agent_id, gate=gate)
        tests = await client.get(f"/api/v1/agents/{agent_id}/tests", headers=_headers())
        assert tests.status_code == 200, tests.text
        assert (tests.json()["publishAllowed"], tests.json()["blockReason"]) == (
            reason is None,
            reason,
        )
        res = await _publish(client, agent_id, 1)
        assert res.status_code == (201 if reason is None else 422), res.text
        if reason is not None:
            assert res.json()["detail"]["reason"] == reason
        await _drain_after_commit()


async def test_a_copilot_change_refused_by_block_says_why(app_session: AppSessionFactory) -> None:
    """The gate's own reason reaches the Copilot's refusal (and the 409 / MCP
    error built from it), not just "cannot be applied"."""
    from oc8.agent_tests.gate import register_test_gate
    from oc8.auth import Principal
    from oc8.copilot.capabilities import InvalidOperation
    from oc8.copilot.proposals import ProposalRejected, apply_proposal, create_proposal

    register_test_gate()
    agent_id = await _copilot_agent(app_session, "block")
    actor = Principal(subject=f"op-{uuid.uuid4().hex[:8]}", tenant_id=TENANT, role="org_admin")
    async with app_session(TENANT) as db:
        proposal = await create_proposal(
            db,
            actor,
            [{"type": "agent.mission.set", "agentId": str(agent_id), "mission": "new"}],
        )
        with pytest.raises(ProposalRejected) as refused:
            await apply_proposal(db, proposal.id, actor)
    cause = refused.value.__cause__
    assert isinstance(cause, InvalidOperation)
    assert cause.reason is not None
    assert "This configuration has not been tested yet." in cause.reason
    assert refused.value.reason == cause.reason
    assert "This configuration has not been tested yet." in str(refused.value)
