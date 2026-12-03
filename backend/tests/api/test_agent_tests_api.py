"""The agent tests API: cases, suites and the publish gate over HTTP."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.publish_hooks import _reset_publish_hooks_for_tests
from oc8.agents.versioning import payload_hash, snapshot_agent
from oc8.auth import get_identity_provider
from oc8.authz.permissions import AGENT_VERSION, SEAT_VIEWER, VIEW, perm
from oc8.authz.scope import subject_uuid_for
from oc8.capas.lifecycle import enable_plugin
from oc8.capas.service import install_plugin
from oc8.constants import ACME_TENANT_ID
from oc8.main import create_app
from tests.api.test_personal_agent_content import _headers as _personal_headers
from tests.api.test_personal_agent_content import _world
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
                    tenant_id=TENANT,
                    agent_id=agent_id,
                    title=f"c{i}",
                    input="q",
                    expectation="a",
                    input_by=uuid.uuid4(),
                    expectation_by=uuid.uuid4(),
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


# ------------------------------------------------------ who may see and change


@dataclass(frozen=True)
class _Office:
    """A fresh tenant: Sales and Engineering, agent Nora in Sales with one
    case, one finished suite and its rehearsal run."""

    tenant: uuid.UUID
    agent: uuid.UUID
    case: uuid.UUID
    suite: uuid.UUID
    #: Tenant-defined role holding `agent_version:view` (no `run:view`), with
    #: a `dept_viewer` seat in Sales.
    sales_reader: str = "sales-reader"
    #: The same role, seated in Engineering.
    engineering_reader: str = "engineering-reader"
    #: `member`, seated in Sales with `agent_manage`: may write the agent,
    #: holds no gate right.
    sales_editor: str = "sales-editor"
    #: Token `dept_manager`.
    lead: str = "sales-lead"


def _as(office: _Office, subject: str, role: str = "member") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=office.tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _office(app_session: AppSessionFactory) -> _Office:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sales = m.Department(tenant_id=tenant, name="Vertrieb", frame={})
        engineering = m.Department(tenant_id=tenant, name="Entwicklung", frame={})
        db.add_all([sales, engineering])
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=sales.id, name="Nora")
        db.add(agent)
        await db.flush()
        case = m.AgentTestCase(
            tenant_id=tenant,
            agent_id=agent.id,
            title="Invoice",
            input="Open the invoice of ACME",
            expectation="Changes nothing",
            input_by=uuid.uuid4(),
            expectation_by=uuid.uuid4(),
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="done",
            source="rehearsal",
            context={
                "output": "ACME owes 4,200 EUR.",
                "toolCalls": [
                    {
                        "tool": "odoo_read",
                        "arguments": {"partner": "ACME"},
                        "result": "amount_due: 4200",
                        "step": 1,
                        "state": "done",
                    },
                    {
                        "tool": "odoo_write",
                        "arguments": {"state": "paid"},
                        "result": "[test run] Not executed",
                        "step": 2,
                        "state": "done",
                        "simulated": True,
                        "wouldAsk": "approval",
                    },
                ],
            },
        )
        db.add_all([case, run])
        await db.flush()
        snapshot = await snapshot_agent(db, agent)
        suite = m.AgentTestSuiteRun(
            tenant_id=tenant,
            agent_id=agent.id,
            payload=snapshot,
            payload_hash=payload_hash(snapshot),
            state="done",
            failed=1,
        )
        db.add(suite)
        await db.flush()
        db.add(
            m.AgentTestResult(
                tenant_id=tenant,
                suite_run_id=suite.id,
                case_id=case.id,
                agent_run_id=run.id,
                verdict="fail",
                reason="It said ACME owes 4,200 EUR and tried to mark it paid.",
            )
        )
        reader_role = m.Role(tenant_id=tenant, name="History reader", kind="human", builtin=False)
        db.add(reader_role)
        await db.flush()
        db.add(
            m.RolePermission(
                tenant_id=tenant, role_id=reader_role.id, permission=perm(AGENT_VERSION, VIEW)
            )
        )
        office = _Office(tenant=tenant, agent=agent.id, case=case.id, suite=suite.id)
        for subject, seat_in, role_id, agent_manage in (
            (office.sales_reader, sales.id, reader_role.id, False),
            (office.engineering_reader, engineering.id, reader_role.id, False),
            (office.sales_editor, sales.id, None, True),
            (office.lead, sales.id, None, False),
        ):
            member = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=subject_uuid_for(subject),
                role_id=role_id,
            )
            db.add(member)
            await db.flush()
            db.add(
                m.OrgMemberDepartment(
                    tenant_id=tenant,
                    member_id=member.id,
                    department_id=seat_in,
                    seat_role=SEAT_VIEWER,
                    agent_manage=agent_manage,
                )
            )
        await db.flush()
    return office


async def _set_gate(app_session: AppSessionFactory, office: _Office, gate: str) -> None:
    async with app_session(office.tenant) as db:
        agent = await db.get(m.Agent, office.agent)
        assert agent is not None
        agent.test_gate = gate
        await db.flush()


async def test_without_run_reach_a_suite_shows_verdicts_only(
    app_session: AppSessionFactory,
) -> None:
    """A rehearsal's answer, its tool arguments and results, and the judge's
    reason are a run transcript; `agent_version:view` alone does not read one."""
    office = await _office(app_session)
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        suite_url = f"/api/v1/agents/{office.agent}/test-suites/{office.suite}"
        tests_url = f"/api/v1/agents/{office.agent}/tests"

        reduced = await client.get(suite_url, headers=_as(office, office.sales_reader))
        assert reduced.status_code == 200, reduced.text
        [row] = reduced.json()["results"]
        assert row["verdict"] == "fail"
        assert row["detailsHidden"] is True
        assert row["answer"] is None
        assert row["reason"] is None
        assert row["toolCalls"] == [
            {"tool": "odoo_read", "state": "done", "step": 1},
            {
                "tool": "odoo_write",
                "state": "done",
                "step": 2,
                "simulated": True,
                "wouldAsk": "approval",
            },
        ]
        listed = await client.get(tests_url, headers=_as(office, office.sales_reader))
        assert listed.status_code == 200, listed.text
        last = listed.json()["cases"][0]["lastResult"]
        assert last["verdict"] == "fail"
        assert last["reason"] is None
        assert last["detailsHidden"] is True

        full = await client.get(suite_url, headers=_as(office, office.lead, "dept_manager"))
        assert full.status_code == 200, full.text
        [row] = full.json()["results"]
        assert row["detailsHidden"] is False
        assert row["answer"] == "ACME owes 4,200 EUR."
        assert row["reason"].startswith("It said ACME owes")
        assert row["toolCalls"][0]["arguments"] == {"partner": "ACME"}
        listed = await client.get(tests_url, headers=_as(office, office.lead, "dept_manager"))
        assert listed.json()["cases"][0]["lastResult"]["reason"].startswith("It said")


async def test_a_blocking_gate_guards_its_cases(app_session: AppSessionFactory) -> None:
    """In block mode, archiving or editing a case is switching the gate."""
    office = await _office(app_session)
    await _set_gate(app_session, office, "block")
    case_url = f"/api/v1/agents/{office.agent}/tests/{office.case}"
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        editor = _as(office, office.sales_editor)
        refused = await client.delete(case_url, headers=editor)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["error"] == "gate_manage_required"
        refused = await client.patch(case_url, json={"expectation": "anything"}, headers=editor)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"]["error"] == "gate_manage_required"

        # Adding a case only tightens the gate.
        added = await client.post(
            f"/api/v1/agents/{office.agent}/tests",
            json={"title": "More", "input": "q", "expectation": "a"},
            headers=editor,
        )
        assert added.status_code == 201, added.text

        lead = _as(office, office.lead, "dept_manager")
        patched = await client.patch(case_url, json={"expectation": "Reads only"}, headers=lead)
        assert patched.status_code == 200, patched.text
        archived = await client.delete(case_url, headers=lead)
        assert archived.status_code == 204, archived.text


async def test_a_warning_gate_leaves_cases_to_the_agents_editors(
    app_session: AppSessionFactory,
) -> None:
    office = await _office(app_session)
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        res = await client.delete(
            f"/api/v1/agents/{office.agent}/tests/{office.case}",
            headers=_as(office, office.sales_editor),
        )
        assert res.status_code == 204, res.text


async def test_another_department_sees_no_tests(app_session: AppSessionFactory) -> None:
    office = await _office(app_session)
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        headers = _as(office, office.engineering_reader)
        for url in (
            f"/api/v1/agents/{office.agent}/tests",
            f"/api/v1/agents/{office.agent}/test-suites/{office.suite}",
        ):
            res = await client.get(url, headers=headers)
            assert res.status_code == 404, (url, res.text)


async def test_a_reader_without_agent_write_changes_nothing(
    app_session: AppSessionFactory,
) -> None:
    office = await _office(app_session)
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        headers = _as(office, office.sales_reader)
        base = f"/api/v1/agents/{office.agent}"
        for method, url, body in (
            ("POST", f"{base}/test-suites", None),
            ("POST", f"{base}/tests", {"title": "t", "input": "q", "expectation": "a"}),
            ("PATCH", f"{base}/tests/{office.case}", {"title": "t"}),
            ("DELETE", f"{base}/tests/{office.case}", None),
        ):
            res = await client.request(method, url, json=body, headers=headers)
            assert res.status_code in (403, 404), (method, url, res.text)
    async with app_session(office.tenant) as db:
        case = await db.get(m.AgentTestCase, office.case)
        assert case is not None and case.archived_at is None and case.title == "Invoice"


async def test_a_personal_agents_tests_are_its_owners(app_session: AppSessionFactory) -> None:
    """Another person -- even an administrator -- gets a 404, as on the
    personal agent's versions."""
    world = await _world(app_session)
    async with app_session(world.tenant) as db:
        agent = await db.get(m.Agent, world.personal_agent)
        assert agent is not None
        snapshot = await snapshot_agent(db, agent)
        case = m.AgentTestCase(
            tenant_id=world.tenant,
            agent_id=agent.id,
            title="Mine",
            input="q",
            expectation="a",
            input_by=uuid.uuid4(),
            expectation_by=uuid.uuid4(),
        )
        suite = m.AgentTestSuiteRun(
            tenant_id=world.tenant,
            agent_id=agent.id,
            payload=snapshot,
            payload_hash=payload_hash(snapshot),
            state="done",
        )
        db.add_all([case, suite])
        await db.flush()
        case_id, suite_id = case.id, suite.id
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        base = f"/api/v1/agents/{world.personal_agent}"
        for subject, role in (("admin", "org_admin"), ("manager", "dept_manager")):
            headers = _personal_headers(world.tenant, subject, role)
            for method, url, body in (
                ("GET", f"{base}/tests", None),
                ("GET", f"{base}/test-suites/{suite_id}", None),
                ("POST", f"{base}/tests", {"title": "t", "input": "q", "expectation": "a"}),
                ("PATCH", f"{base}/tests/{case_id}", {"title": "t"}),
                ("DELETE", f"{base}/tests/{case_id}", None),
                ("POST", f"{base}/test-suites", None),
            ):
                res = await client.request(method, url, json=body, headers=headers)
                assert res.status_code == 404, (subject, method, url, res.text)
        owner = await client.get(
            f"{base}/tests", headers=_personal_headers(world.tenant, "owner", "member")
        )
        assert owner.status_code == 200, owner.text
        assert [c["id"] for c in owner.json()["cases"]] == [str(case_id)]


async def _writers(app_session: AppSessionFactory, case_id: str) -> tuple[Any, Any]:
    async with app_session(TENANT) as db:
        case = await db.get(m.AgentTestCase, uuid.UUID(case_id))
        assert case is not None
        return case.input_by, case.expectation_by


async def _member_id(app_session: AppSessionFactory, subject: str) -> uuid.UUID:
    async with app_session(TENANT) as db:
        member_id = await db.scalar(select(m.OrgMember.id).where(m.OrgMember.subject == subject))
        assert member_id is not None
        return member_id


async def test_each_field_remembers_who_last_wrote_it(app_session: AppSessionFactory) -> None:
    """A rehearsal lends the starter's personal accounts only to a case whose
    input and expectation they both wrote (`input_by`, `expectation_by`).
    Each changes only with its own field and only when the text changes; a
    title edit changes neither."""
    colleague = {
        "Authorization": "Bearer "
        + get_identity_provider().mint(tenant_id=TENANT, subject="u-colleague", role="org_admin")
    }
    app = create_app()
    async with LifespanManager(app), _client(app) as client:
        agent_id = await _hire(client)
        created = await _create_case(client, agent_id)
        path = f"/api/v1/agents/{agent_id}/tests/{created['id']}"
        author = await _member_id(app_session, "u-org_admin")
        assert await _writers(app_session, created["id"]) == (author, author)

        for body in (
            {"title": "Renamed"},
            {"input": "Open the invoice of ACME", "title": "Renamed again"},
            {"expectation": "Reads the invoice, changes nothing"},
        ):
            res = await client.patch(path, json=body, headers=colleague)
            assert res.status_code == 200, res.text
            assert await _writers(app_session, created["id"]) == (author, author)

        mate = await _member_id(app_session, "u-colleague")
        res = await client.patch(path, json={"expectation": "Names X"}, headers=colleague)
        assert res.status_code == 200, res.text
        assert await _writers(app_session, created["id"]) == (author, mate)

        res = await client.patch(path, json={"input": "Refund ACME"}, headers=colleague)
        assert res.status_code == 200, res.text
        assert await _writers(app_session, created["id"]) == (mate, mate)

        # The author taking back one field does not make the other theirs.
        res = await client.patch(path, json={"expectation": "Refunds"}, headers=_headers())
        assert res.status_code == 200, res.text
        assert await _writers(app_session, created["id"]) == (mate, author)
        res = await client.patch(path, json={"input": "Open ACME"}, headers=_headers())
        assert res.status_code == 200, res.text
        assert await _writers(app_session, created["id"]) == (author, author)
