"""Web access asks per host on the isolated runtime's /tool (b_web_access):
the card carries what "always allow" reads, like the in-process engine's;
the approved re-run records the host on the run's harness state; and a host
the person named on a chat turn passes."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.modelrouter import ToolCall
from tests.api.test_internal_agent import _plain_agent_run, _post_tool
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

pytestmark = pytest.mark.asyncio

_URL = "https://a.example/x"


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return "page text", "text/plain"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


async def test_a_web_access_card_carries_what_always_allow_reads(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == []
    async with app_session(tenant) as db:
        (card,) = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalars()
    assert card.payload["tool"] == "fetch_url"
    assert card.payload["scope"] == "a.example"
    assert card.payload["risk_tier"] == "write"
    assert "connection_id" in card.payload and card.payload["connection_id"] is None


async def test_the_approved_call_records_its_host_for_the_run(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    sig = call_sig(ToolCall(id="c1", name="fetch_url", arguments={"url": _URL}))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db,
            tenant,
            resolved_tool_approvals=[{"sig": sig, "decision": "approve", "approval_id": "a1"}],
        )
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == [_URL]
    code, body = await _post_tool(
        tenant, agent_id, run_id, "fetch_url", {"url": "https://a.example/y"}, call_id="c2"
    )
    assert code == 200, body
    assert fetched == [_URL, "https://a.example/y"]
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        assert stored.context["harness"]["web_scopes"] == ["a.example"]


async def test_a_host_the_person_named_passes_on_a_chat_turn(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db,
            tenant,
            turn_message="Lies bitte a.example/x",
            turn_role="user",
            originating_operator="anna",
        )
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == [_URL]
    code, body = await _post_tool(
        tenant, agent_id, run_id, "fetch_url", {"url": "https://b.example/"}, call_id="c2"
    )
    assert code == 200, body
    assert fetched == [_URL]


async def test_a_url_in_a_triggered_runs_task_text_asks(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    """A run's task text can come from a trigger (an incoming e-mail): a host
    in it is nobody's consent."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        run.context = {**run.context, "task": f"Neue Mail: bitte {_URL} lesen"}
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == []


@pytest.mark.parametrize("url", ["https://x@evil.com/", "https://evil.com\\@good.com/"])
async def test_an_unclear_host_is_refused_on_a_copilot_chat_and_never_fetched(
    app_session: AppSessionFactory, fetched: list[str], url: str
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db, tenant, turn_message=f"Lies {url}", turn_role="user", web_search=True
        )
        agent.is_tenant_assistant = True
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": url})
    assert code == 200, body
    assert "could not be determined unambiguously" in body["output"]
    assert fetched == []


# -- a web card on a member's own chat turn is that person's card ---------------


async def _member_chat_run(
    db: Any, tenant: uuid.UUID, *, assistant: bool = False, personal: bool = False
) -> tuple[m.Agent, m.AgentRun, m.OrgMember]:
    """An isolated agent's chat turn its conversation's own member wrote; the
    member holds a seat in the agent's department."""
    agent, task, run = await _plain_agent_run(db, tenant)
    agent.is_tenant_assistant = assistant
    member = m.OrgMember(
        tenant_id=tenant, subject="anna", subject_uuid=uuid.uuid4(), display_name="Anna"
    )
    db.add(member)
    await db.flush()
    if personal:
        # The member's own personal department (closed frame, owned by them).
        department = await db.get(m.Department, agent.department_id)
        assert department is not None
        department.kind = "personal"
        department.owner_member_id = member.id
        department.frame = {**(department.frame or {}), "closed": True}
        await db.flush()
    db.add(
        m.OrgMemberDepartment(
            tenant_id=tenant,
            member_id=member.id,
            department_id=agent.department_id,
            seat_role="dept_viewer",
        )
    )
    session = m.ChatSession(
        tenant_id=tenant, agent_id=agent.id, member_id=member.id, task_id=task.id
    )
    db.add(session)
    await db.flush()
    run.source = "chat"
    run.context = {
        **run.context,
        "turn_message": "Was steht da Neues?",
        "turn_role": "user",
        "originating_operator": "anna",
        "for_member": str(member.id),
        "chat_session_id": str(session.id),
        "door": "web",
    }
    await db.flush()
    return agent, run, member


async def _cards(tenant: uuid.UUID, app_session: AppSessionFactory) -> list[m.ApprovalRequest]:
    async with app_session(tenant) as db:
        rows = await db.execute(
            select(m.ApprovalRequest)
            .where(m.ApprovalRequest.tenant_id == tenant)
            .order_by(m.ApprovalRequest.created_at)
        )
        return list(rows.scalars())


async def test_a_web_card_on_the_members_own_chat_turn_is_theirs_and_always_allowable(
    app_session: AppSessionFactory, fetched: list[str], redis_url: str
) -> None:
    """The isolated runtime raises it as the person's own card (filed in no
    department) that offers "always allow"; the agent's department decides
    after the person, and the resumed leg runs the call. Once allowed, the
    rule answers the next turn's person card -- never the department's
    stage."""
    from oc8.approvals import decide_approval
    from oc8.approvals.allow_rules import (
        auto_decide_by_rules,
        create_rule_from_approval,
        rule_eligible,
    )
    from oc8.approvals.repo import department_after_person, direct_access_owner
    from oc8.auth.principal import Principal
    from oc8.authz.scope import HumanActor, scope_for_principal

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, member = await _member_chat_run(db, tenant)
        agent_id, run_id, member_id = agent.id, run.id, member.id
        dept_id = agent.department_id
        session_id = run.context["chat_session_id"]
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == []
    (card,) = await _cards(tenant, app_session)
    assert card.department_id is None
    assert card.payload["direct_access"]["decider"] == "member"
    assert card.payload["direct_access"]["member_id"] == str(member_id)
    assert card.payload["direct_access"]["session_id"] == session_id
    # The agent's department decides after the person, as for a direct write.
    assert card.payload["direct_access"]["department_id"] == str(dept_id)
    assert department_after_person(card) == dept_id
    assert card.payload["scope"] == "a.example"
    assert direct_access_owner(card) == member_id
    assert rule_eligible(card)

    async with app_session(tenant) as db:
        card = await db.get(m.ApprovalRequest, card.id)
        assert card is not None
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        stored.state = "waiting_for_approval"
        await db.flush()
        principal = Principal(subject="anna", tenant_id=tenant, role="member")
        seated, scope = await scope_for_principal(db, principal, upsert=True)
        assert seated is not None
        decided = await decide_approval(
            db,
            card,
            decision="approve",
            tenant_id=tenant,
            actor=HumanActor(principal=principal, member=seated, scope=scope),
        )
        # The person's approval wakes nothing: the department is asked.
        assert decided.resumed_run_id is None
        rule = await create_rule_from_approval(db, approval=card, member_id=member_id)
        assert rule.scope == "a.example"
        (stage,) = await _department_stages(db, tenant)
        assert stage.status == "pending" and stage.department_id == dept_id
        done = await decide_approval(
            db,
            stage,
            decision="approve",
            tenant_id=tenant,
            actor=await _department_approver(db, tenant, dept_id),
        )
        assert done.resumed_run_id == run_id
        stored.state = "running"
        await db.flush()
    # The resumed leg runs the call both stages approved.
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert fetched == [_URL]

    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        later = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            task_id=stored.task_id,
            state="running",
            source="chat",
            context={
                k: v for k, v in stored.context.items() if k not in ("harness", "isolated_result")
            }
            | {"turn_message": "Und jetzt?"},
        )
        stored.state = "done"
        db.add(later)
        await db.flush()
        later_id = later.id
    before = {c.id for c in await _cards(tenant, app_session)}
    code, body = await _post_tool(
        tenant, agent_id, later_id, "fetch_url", {"url": "https://a.example/y"}, call_id="c2"
    )
    assert code == 200, body
    assert body["status"] == "waiting_for_approval", body
    async with app_session(tenant) as db:
        later = await db.get(m.AgentRun, later_id)
        assert later is not None
        later.state = "waiting_for_approval"
        await db.flush()
        # The rule answers the person's card, never the department's stage.
        assert await auto_decide_by_rules(db, run=later) == []
    second = [c for c in await _cards(tenant, app_session) if c.id not in before]
    person = [c for c in second if c.payload["direct_access"]["decider"] == "member"]
    stages = [c for c in second if c.payload["direct_access"]["decider"] == "department"]
    assert [c.status for c in person] == ["approved"]
    assert person[0].payload["scope"] == "a.example"
    assert [c.status for c in stages] == ["pending"]
    assert stages[0].department_id == dept_id


async def test_a_personal_agents_web_card_asks_its_owner_once(
    app_session: AppSessionFactory, fetched: list[str], redis_url: str
) -> None:
    """A personal agent in its owner's chat: one card, the owner's, with no
    personal-department stage after it; always allow then clears the next
    turn's card."""
    from oc8.approvals import decide_approval
    from oc8.approvals.allow_rules import (
        auto_decide_by_rules,
        create_rule_from_approval,
        rule_eligible,
    )
    from oc8.approvals.repo import department_after_person
    from oc8.auth.principal import Principal
    from oc8.authz.scope import HumanActor, scope_for_principal

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, member = await _member_chat_run(db, tenant, personal=True)
        agent_id, run_id, member_id = agent.id, run.id, member.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    (card,) = await _cards(tenant, app_session)
    assert card.payload["direct_access"]["decider"] == "member"
    assert card.payload["direct_access"]["department_id"] is None
    assert department_after_person(card) is None
    assert rule_eligible(card)

    async with app_session(tenant) as db:
        card = await db.get(m.ApprovalRequest, card.id)
        assert card is not None
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        stored.state = "waiting_for_approval"
        await db.flush()
        principal = Principal(subject="anna", tenant_id=tenant, role="member")
        seated, scope = await scope_for_principal(db, principal, upsert=True)
        assert seated is not None
        decided = await decide_approval(
            db,
            card,
            decision="approve",
            tenant_id=tenant,
            actor=HumanActor(principal=principal, member=seated, scope=scope),
        )
        assert decided.resumed_run_id == run_id
        assert await _department_stages(db, tenant) == []
        await create_rule_from_approval(db, approval=card, member_id=member_id)
        later = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            task_id=stored.task_id,
            state="running",
            source="chat",
            context={
                k: v for k, v in stored.context.items() if k not in ("harness", "isolated_result")
            }
            | {"turn_message": "Und jetzt?"},
        )
        stored.state = "done"
        db.add(later)
        await db.flush()
        later_id = later.id
    code, body = await _post_tool(
        tenant, agent_id, later_id, "fetch_url", {"url": "https://a.example/y"}, call_id="c2"
    )
    assert code == 200, body
    assert body["status"] == "waiting_for_approval", body
    async with app_session(tenant) as db:
        later = await db.get(m.AgentRun, later_id)
        assert later is not None
        later.state = "waiting_for_approval"
        await db.flush()
        assert await auto_decide_by_rules(db, run=later) == [later_id]
        assert await _department_stages(db, tenant) == []
    assert all(c.status == "approved" for c in await _cards(tenant, app_session))


async def _department_stages(db: Any, tenant: uuid.UUID) -> list[m.ApprovalRequest]:
    rows = await db.execute(
        select(m.ApprovalRequest)
        .where(m.ApprovalRequest.tenant_id == tenant)
        .execution_options(populate_existing=True)
    )
    return [
        c
        for c in rows.scalars()
        if (c.payload.get("direct_access") or {}).get("decider") == "department"
    ]


async def _department_approver(db: Any, tenant: uuid.UUID, department_id: uuid.UUID) -> Any:
    """An approver seated in the agent's department."""
    from oc8.auth.principal import Principal
    from oc8.authz.permissions import MEMBER_ROLE, SEAT_APPROVER
    from oc8.authz.scope import HumanActor, scope_for_principal

    principal = Principal(subject="hos", tenant_id=tenant, role=MEMBER_ROLE)
    member, _scope = await scope_for_principal(db, principal, upsert=True)
    assert member is not None
    db.add(
        m.OrgMemberDepartment(
            tenant_id=tenant,
            member_id=member.id,
            department_id=department_id,
            seat_role=SEAT_APPROVER,
        )
    )
    await db.flush()
    member, scope = await scope_for_principal(db, principal, upsert=True)
    assert member is not None
    return HumanActor(principal=principal, member=member, scope=scope)


async def test_a_copilot_web_card_on_the_members_own_turn_is_theirs(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    from oc8.approvals.allow_rules import rule_eligible

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, member = await _member_chat_run(db, tenant, assistant=True)
        # Web on for the message: the Copilot is offered fetch_url.
        run.context = {**run.context, "web_search": True}
        await db.flush()
        agent_id, run_id, member_id = agent.id, run.id, member.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    (card,) = await _cards(tenant, app_session)
    assert card.department_id is None
    assert card.payload["direct_access"]["member_id"] == str(member_id)
    # The Copilot acts for the person alone: no department stage after them.
    assert card.payload["direct_access"]["department_id"] is None
    assert rule_eligible(card)


async def test_a_web_card_on_a_scheduled_run_stays_the_departments(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    from oc8.approvals.allow_rules import rule_eligible

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant, originating_operator="anna")
        run.source = "cron"
        await db.flush()
        agent_id, run_id, dept_id = agent.id, run.id, agent.department_id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    (card,) = await _cards(tenant, app_session)
    assert "direct_access" not in card.payload
    assert card.department_id == dept_id
    assert not rule_eligible(card)


# -- only the core web tools ask; the tool's own refusal comes first -------------


async def test_a_connections_own_fetch_url_is_not_web_gated(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """`web.fetch_url` is the connection's tool, routed to the bare name: the
    connection's own frame decides it, never the web ask, and it records no
    approved host for the core fetch_url."""
    calls: list[str] = []

    class _Session:
        tools: list[Any] = []

        def __init__(self, *a: Any, **kw: Any) -> None:
            pass

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *a: Any) -> None:
            return None

        async def call(self, name: str, arguments: dict[str, Any]) -> str:
            calls.append(name)
            return "the connection's page"

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Session)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(
            tenant_id=tenant,
            name="Vertrieb",
            frame={"tools": {"web": {"enabled": True, "read": True, "modify": True}}},
        )
        db.add(dept)
        await db.flush()
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Nora",
            status="running",
            narrowing={},
            definition={},
            presentation={},
        )
        db.add(agent)
        await db.flush()
        conn = m.McpConnection(
            tenant_id=tenant,
            department_id=dept.id,
            name="web",
            transport="stdio",
            server_url="stdio://web",
            connected=True,
            config={"command": "x", "args": []},
            scopes={"read": ["fetch_url"]},
        )
        task = m.Task(
            tenant_id=tenant,
            department_id=dept.id,
            assigned_agent_id=agent.id,
            title="Angebot",
            state="in_progress",
        )
        db.add_all([conn, task])
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            task_id=task.id,
            state="running",
            context={
                **NOBODY_ASKED,
                "task": "x",
                "mcp_connection_id": str(conn.id),
                "tool_routes": {"web.fetch_url": ["web", "fetch_url"]},
            },
        )
        db.add(run)
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "web.fetch_url", {"url": _URL})
    assert code == 200, body
    assert body["status"] == "ok", body
    assert calls == ["fetch_url"]
    assert fetched == []
    assert await _cards(tenant, app_session) == []
    async with app_session(tenant) as db:
        stored = await db.get(m.AgentRun, run_id)
        assert stored is not None
        assert not (stored.context.get("harness") or {}).get("web_scopes")


@pytest.mark.parametrize(
    ("ctx", "definition", "refusal"),
    [
        ({}, {"web_search": False}, "WEB_SEARCH_AGENT_OFF"),
        ({"contains_restricted": True}, {}, "WEB_SEARCH_RESTRICTED"),
        ({"web_searches": 6}, {}, "WEB_SEARCH_LIMIT"),
    ],
    ids=["switch-off", "restricted", "limit"],
)
async def test_a_search_the_tool_refuses_is_refused_without_a_card(
    app_session: AppSessionFactory,
    ctx: dict[str, Any],
    definition: dict[str, Any],
    refusal: str,
) -> None:
    from oc8.agent import control_tools

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant, **ctx)
        agent.definition = definition
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "web_search", {"query": "oc8"})
    assert code == 200, body
    assert body["output"].endswith(getattr(control_tools, refusal).removeprefix("ERROR: "))
    assert await _cards(tenant, app_session) == []


async def test_a_copilot_fetch_not_offered_on_the_turn_is_refused_without_a_card(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    from oc8.agent.control_tools import FETCH_NOT_OFFERED

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run, _member = await _member_chat_run(db, tenant, assistant=True)
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": _URL})
    assert code == 200, body
    assert body["output"].endswith(FETCH_NOT_OFFERED.removeprefix("ERROR: "))
    assert fetched == []
    assert await _cards(tenant, app_session) == []


async def test_a_held_connection_write_carries_what_always_allow_reads(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parity with the in-process engine: a write the basic setting holds
    stores its tier, its connection and why it was held, so "Immer erlauben"
    is offered alike in both runtimes."""
    from oc8.approvals.allow_rules import rule_eligible
    from oc8.guardrails.card_rule import rule_offered
    from tests.api.test_internal_agent import _EmptySchemaSession, _mcp_backed_run

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _EmptySchemaSession)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
        conn_id = (
            await db.execute(select(m.McpConnection.id).where(m.McpConnection.name == "odoo"))
        ).scalar_one()
    code, body = await _post_tool(tenant, agent_id, run_id, "create_record", {"id": 7})
    assert code == 200 and body["status"] == "waiting_for_approval", body
    async with app_session(tenant) as db:
        (card,) = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalars()
    assert card.payload["risk_tier"] == "write"
    assert card.payload["connection_id"] == str(conn_id)
    assert card.payload["guardrail"] == {
        "source": "basic",
        "rule_id": None,
        "state": "approval",
        "connection": "odoo",
        "tool": "create_record",
    }
    assert rule_offered(card)
    # A department's card: no personal standing approval answers it.
    assert not rule_eligible(card)
