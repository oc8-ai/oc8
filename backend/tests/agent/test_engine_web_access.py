"""Web access asks per host on the in-process engine (b_web_access): a host or
a search the person approved themselves on the turn passes, any other asks
(with the fields "always allow" reads), and a host approved on one leg of a
run passes on the next leg too."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from tests.agent.test_engine_parallel_reads import _fixture, _ScriptedStream, _turn
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.agent.harness.stages.b_web_access import RUN_CONTEXT_KEY
from oc8.modelrouter import ToolCall
from oc8.runtime.approval_resume import Decisions

pytestmark = pytest.mark.asyncio


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return "page text", "text/plain"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


def _fetch(call_id: str, url: str) -> ToolCall:
    return ToolCall(id=call_id, name="fetch_url", arguments={"url": url})


async def _copilot_chat(
    db: Any, tenant: uuid.UUID, said: str, **turn: Any
) -> tuple[m.Agent, m.AgentRun]:
    agent, _conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
    agent.is_tenant_assistant = True
    session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=uuid.uuid4())
    db.add(session)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        state="running",
        source="chat",
        context={
            "task": f"Alice: {said}",
            "turn_message": said,
            "turn_role": "user",
            "originating_operator": "alice",
            "chat_session_id": str(session.id),
            **turn,
        },
    )
    db.add(run)
    await db.flush()
    return agent, run


async def _approvals(db: Any, tenant: uuid.UUID) -> list[m.ApprovalRequest]:
    rows = await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
    return list(rows.scalars())


async def test_a_host_the_person_named_passes_in_a_copilot_chat(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent

    script = _ScriptedStream(
        [_turn("", _fetch("c1", "https://named.example/pricing")), _turn("It costs 5.")]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, "Was steht auf https://named.example/a?")
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert fetched == ["https://named.example/pricing"]
        assert await _approvals(db, tenant) == []


async def test_a_host_the_person_did_not_name_asks_in_a_copilot_chat(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent

    script = _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("unused")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, "Was steht auf https://named.example/a?")
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert fetched == []
        (card,) = await _approvals(db, tenant)
        assert card.payload["tool"] == "fetch_url"
        assert card.payload["scope"] == "other.example"
        assert card.payload["risk_tier"] == "write"
        assert "connection_id" in card.payload and card.payload["connection_id"] is None
        assert "other.example" in card.payload["preview"]


async def test_a_host_approved_on_one_leg_passes_on_the_next(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """Leg 1 runs the approved fetch to a.example, then is held on b.example;
    leg 2 (the resume, a new run_agent call) fetches a.example again without
    a card."""
    from oc8.agent.engine import run_agent

    first = _fetch("c1", "https://a.example/1")
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn = await _fixture(
            db,
            tenant,
            tool_scopes={"read": ["read_a"]},
            agent_definition={"autonomy": "autonomous"},
        )
        # Both legs start from the same prompt but are scripted to answer it
        # differently. With Redis up (any earlier test that started it) the
        # department's prompt cache would hand leg 2 leg 1's first answer --
        # the fetch of a.example/1 again -- so the scripted answers decide here.
        department = await db.get(m.Department, agent.department_id)
        assert department is not None
        department.prompt_caching_enabled = False
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", context={"task": "go"}
        )
        db.add(run)
        await db.flush()

        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream(
                [_turn("", first), _turn("", _fetch("c2", "https://b.example/")), _turn("x")]
            ),
        )
        leg1 = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=None,
            run_id=run.id,
            pre_decided=Decisions.of({call_sig(first): "approve"}),
        )
        assert leg1.status == "waiting_for_approval", leg1
        assert fetched == ["https://a.example/1"]
        await db.refresh(run)
        assert run.context[RUN_CONTEXT_KEY] == ["a.example"]
        (card,) = await _approvals(db, tenant)
        assert card.payload["scope"] == "b.example"

        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c3", "https://a.example/2")), _turn("Done.")]),
        )
        leg2 = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert leg2.status == "done", leg2
        assert fetched == ["https://a.example/1", "https://a.example/2"]
        assert len(await _approvals(db, tenant)) == 1


async def test_an_oc8_notice_turn_naming_a_host_still_asks(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """A notice turn's text is oc8's (and the Copilot's proposal), not the
    person's own words: the host in it is no consent."""
    from oc8.agent.engine import run_agent

    script = _ScriptedStream(
        [_turn("", _fetch("c1", "https://named.example/pricing")), _turn("unused")]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(
            db,
            tenant,
            "Vorschlag angenommen: https://named.example/a",
            turn_role="followup",
            notice={"kind": "proposal"},
            door="web",
        )
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert fetched == []


@pytest.mark.parametrize("url", ["https://x@evil.com/", "https://evil.com\\@good.com/"])
async def test_an_unclear_host_is_refused_on_the_routine_path_and_never_fetched(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    fetched: list[str],
    url: str,
) -> None:
    """A Copilot chat (no bound connection: fetch_url runs under the routine
    frame denial) still goes through the gate, which refuses the URL."""
    from oc8.agent.engine import run_agent

    script = _ScriptedStream([_turn("", _fetch("c1", url)), _turn("Could not read it.")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, f"Lies {url}", web_search=True)
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert fetched == []
        assert await _approvals(db, tenant) == []
        (call,) = [t for t in result.tool_calls if t.get("tool") == "fetch_url"]
        assert "could not be determined unambiguously" in json.dumps(call)


# -- a web card on a member's own chat turn is that person's card ---------------


async def _member_chat(
    db: Any, tenant: uuid.UUID, said: str, *, assistant: bool, personal: bool = False, **turn: Any
) -> tuple[m.Agent, m.AgentRun, m.OrgMember]:
    """A chat turn the conversation's own member wrote at the composer, for
    the Copilot or for an ordinary agent; the member holds a seat in the
    agent's department (what the chat's decision door admits)."""
    from oc8.agent.engine import open_run_task

    agent, _conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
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
    session = m.ChatSession(tenant_id=tenant, agent_id=agent.id, member_id=member.id)
    db.add(session)
    await db.flush()
    task = await open_run_task(db, agent=agent, task_text="chat", tenant_id=tenant)
    session.task_id = task.id
    run = await _turn_run(db, tenant, agent, session, member, said, **turn)
    return agent, run, member


async def _turn_run(
    db: Any,
    tenant: uuid.UUID,
    agent: m.Agent,
    session: m.ChatSession,
    member: m.OrgMember,
    said: str,
    **turn: Any,
) -> m.AgentRun:
    context: dict[str, Any] = {
        "task": f"Anna: {said}",
        "turn_message": said,
        "turn_role": "user",
        "chat_session_id": str(session.id),
        "originating_operator": member.subject,
        "for_member": str(member.id),
        "door": "web",
        **({"on_behalf_of": str(member.id)} if agent.is_tenant_assistant else {}),
        **turn,
    }
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=session.task_id,
        state="running",
        source="chat",
        context=context,
    )
    db.add(run)
    await db.flush()
    return run


@pytest.mark.parametrize("assistant", [True, False], ids=["copilot", "agent"])
async def test_a_web_card_on_the_members_own_chat_turn_is_theirs_and_always_allowable(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    fetched: list[str],
    assistant: bool,
    redis_url: str,
) -> None:
    """The card goes to the person chatting first (filed in no department)
    and offers "always allow". A department agent's department decides after
    the person, as for a direct write; the Copilot's card is the person's
    alone. Once allowed, the rule answers a later turn's card for the same
    host -- the person's stage only, never the department's."""
    from oc8.agent.engine import run_agent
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
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("x")]),
        )
        # The person named a page (the Copilot is offered fetch_url for it);
        # the model reaches another host, which asks.
        agent, run, member = await _member_chat(
            db, tenant, "Vergleich das mit named.example/a", assistant=assistant
        )
        first = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert first.status == "waiting_for_approval", first
        (card,) = await _approvals(db, tenant)
        assert card.department_id is None
        assert card.payload["direct_access"]["decider"] == "member"
        assert card.payload["direct_access"]["member_id"] == str(member.id)
        assert card.payload["direct_access"]["session_id"] == run.context["chat_session_id"]
        # The agent's department decides after the person; the Copilot's card
        # is the person's alone.
        assert card.payload["direct_access"]["department_id"] == (
            None if assistant else str(agent.department_id)
        )
        assert department_after_person(card) == (None if assistant else agent.department_id)
        assert card.payload["scope"] == "other.example"
        assert direct_access_owner(card) == member.id
        assert rule_eligible(card)
        assert "other.example" in card.title

        run.state = "waiting_for_approval"
        await db.flush()
        principal = Principal(subject="anna", tenant_id=tenant, role="member")
        seated, scope = await scope_for_principal(db, principal, upsert=True)
        assert seated is not None and seated.id == member.id
        decided = await decide_approval(
            db,
            card,
            decision="approve",
            tenant_id=tenant,
            actor=HumanActor(principal=principal, member=seated, scope=scope),
        )
        rule = await create_rule_from_approval(db, approval=card, member_id=member.id)
        assert rule.scope == "other.example"
        if assistant:
            assert decided.resumed_run_id == run.id
            assert await _department_stages(db, tenant) == []
        else:
            # The person's approval wakes nothing: the department is asked.
            assert decided.resumed_run_id is None
            (stage,) = await _department_stages(db, tenant)
            assert stage.status == "pending"
            assert stage.department_id == agent.department_id
            assert stage.payload["direct_access"]["member_approval_id"] == str(card.id)
            approver = await _department_approver(db, tenant, agent.department_id)
            done = await decide_approval(
                db, stage, decision="approve", tenant_id=tenant, actor=approver
            )
            assert done.resumed_run_id == run.id
        run.state = "done"
        await db.flush()

        # A later turn of the same conversation reaches the same host.
        session = await db.get(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        assert session is not None
        later = await _turn_run(db, tenant, agent, session, member, "Und named.example/b?")
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c2", "https://other.example/y")), _turn("x")]),
        )
        second = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=later.id
        )
        assert second.status == "waiting_for_approval", second
        later.state = "waiting_for_approval"
        await db.flush()
        before = {c.id for c in await _approvals(db, tenant)}
        # The rule answers the person's card, never the department's stage.
        assert await auto_decide_by_rules(db, run=later) == ([later.id] if assistant else [])
        new_cards = [c for c in await _approvals(db, tenant) if c.id not in before]
        person = next(
            c
            for c in await _approvals(db, tenant)
            if c.payload.get("run_id") == str(later.id)
            and c.payload["direct_access"]["decider"] == "member"
        )
        assert person.status == "approved"
        if assistant:
            assert new_cards == []
        else:
            (stage,) = new_cards
            assert stage.payload["direct_access"]["decider"] == "department"
            assert stage.status == "pending"
            assert stage.department_id == agent.department_id
            assert await auto_decide_by_rules(db, run=later) == []
        # Nothing ran here: the resumed legs are the executor's.
        assert fetched == []


async def test_a_personal_agents_web_card_asks_its_owner_once(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    fetched: list[str],
    redis_url: str,
) -> None:
    """A personal agent in its owner's chat: one card, the owner's, with no
    personal-department stage after it (only that owner would decide it);
    always allow then clears the next turn's card."""
    from oc8.agent.engine import run_agent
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
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("x")]),
        )
        agent, run, member = await _member_chat(
            db, tenant, "Vergleich das mit named.example/a", assistant=False, personal=True
        )
        first = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert first.status == "waiting_for_approval", first
        (card,) = await _approvals(db, tenant)
        assert card.payload["direct_access"]["decider"] == "member"
        assert card.payload["direct_access"]["department_id"] is None
        assert department_after_person(card) is None
        assert rule_eligible(card)

        run.state = "waiting_for_approval"
        await db.flush()
        principal = Principal(subject="anna", tenant_id=tenant, role="member")
        seated, scope = await scope_for_principal(db, principal, upsert=True)
        assert seated is not None and seated.id == member.id
        decided = await decide_approval(
            db,
            card,
            decision="approve",
            tenant_id=tenant,
            actor=HumanActor(principal=principal, member=seated, scope=scope),
        )
        assert decided.resumed_run_id == run.id
        assert await _department_stages(db, tenant) == []
        await create_rule_from_approval(db, approval=card, member_id=member.id)
        run.state = "done"
        await db.flush()

        session = await db.get(m.ChatSession, uuid.UUID(run.context["chat_session_id"]))
        assert session is not None
        later = await _turn_run(db, tenant, agent, session, member, "Und named.example/b?")
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c2", "https://other.example/y")), _turn("x")]),
        )
        second = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=later.id
        )
        assert second.status == "waiting_for_approval", second
        later.state = "waiting_for_approval"
        await db.flush()
        assert await auto_decide_by_rules(db, run=later) == [later.id]
        assert await _department_stages(db, tenant) == []
        assert all(c.status == "approved" for c in await _approvals(db, tenant))


async def _department_stages(db: Any, tenant: uuid.UUID) -> list[m.ApprovalRequest]:
    return [
        c
        for c in await _approvals(db, tenant)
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


async def test_a_web_card_on_a_scheduled_run_stays_the_departments(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent
    from oc8.approvals.allow_rules import rule_eligible

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("x")]),
        )
        agent, _conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            source="cron",
            context={"task": "Lies https://other.example/x", "originating_operator": "anna"},
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        (card,) = await _approvals(db, tenant)
        assert "direct_access" not in card.payload
        assert card.department_id == agent.department_id
        assert not rule_eligible(card)


# -- the tool's own refusal comes before the web ask ------------------------------


async def test_a_copilot_fetch_not_offered_on_the_turn_is_refused_without_a_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    """Nothing named and Web off: fetch_url is not the Copilot's on this
    turn. Asking a person about the host would lead only to that refusal."""
    from oc8.agent.control_tools import FETCH_NOT_OFFERED
    from oc8.agent.engine import run_agent

    script = _ScriptedStream([_turn("", _fetch("c1", "https://other.example/x")), _turn("Ok.")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, "Was gibt's Neues?")
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert fetched == []
        assert await _approvals(db, tenant) == []
        (call,) = [t for t in result.tool_calls if t.get("tool") == "fetch_url"]
        assert FETCH_NOT_OFFERED.removeprefix("ERROR: ")[:40] in json.dumps(call)


@pytest.mark.parametrize(
    ("ctx", "definition"),
    [({}, {"web_search": False}), ({"web_searches": 6}, {})],
    ids=["switch-off", "limit"],
)
async def test_a_search_the_tool_refuses_is_refused_without_a_card(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    ctx: dict[str, Any],
    definition: dict[str, Any],
) -> None:
    from oc8.agent.engine import run_agent

    search = ToolCall(id="c1", name="web_search", arguments={"query": "oc8"})
    script = _ScriptedStream([_turn("", search), _turn("Ok.")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn = await _fixture(
            db, tenant, tool_scopes={"read": ["read_a"]}, agent_definition=definition
        )
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent.id,
            state="running",
            source="cron",
            context={"task": "go", **ctx},
        )
        db.add(run)
        await db.flush()
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "done", result
        assert await _approvals(db, tenant) == []
