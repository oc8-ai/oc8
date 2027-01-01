"""GET /agents/{id}/live (spec §3.1): who may read it, who may switch on
"All runs", and that the wire never carries a colleague's chat text."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.main import create_app
from oc8.world.given import GIVEN_KEY
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio


def _h(tenant: uuid.UUID, subject: str, role: str) -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _agent(app_session: AppSessionFactory, tenant: uuid.UUID) -> uuid.UUID:
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Ops", frame={})
        db.add(dept)
        await db.flush()
        agent = m.Agent(tenant_id=tenant, department_id=dept.id, name="A")
        db.add(agent)
        await db.flush()
        return agent.id


async def _bobs_chat_and_a_schedule(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Bob's chat run (+ a sub-run it delegated, + an attachment on his
    message), and one scheduled run."""
    async with app_session(tenant) as db:
        bob = m.OrgMember(
            tenant_id=tenant, subject="bob", subject_uuid=uuid.uuid4(), display_name="Bob"
        )
        db.add(bob)
        await db.flush()
        session = m.ChatSession(tenant_id=tenant, agent_id=agent_id, member_id=bob.id)
        db.add(session)
        await db.flush()
        msg = m.ChatMessage(
            tenant_id=tenant, session_id=session.id, role="user", content="BOB SECRET"
        )
        db.add(msg)
        await db.flush()
        db.add(
            m.FileAttachment(
                tenant_id=tenant,
                owner_type="chat_message",
                owner_id=msg.id,
                filename="bob-payslip.pdf",
                content_type="application/pdf",
                size_bytes=3,
                bucket_key=f"t/{uuid.uuid4()}",
            )
        )
        chat_ctx = {
            "chat_session_id": str(session.id),
            "originating_operator": "bob",
            "task": "User: BOB SECRET",
        }
        bob_run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            source="chat",
            state="done",
            context={**chat_ctx, "output": "the answer", "steps": 2},
        )
        sub_run = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            source="delegation",
            state="done",
            context={**chat_ctx, "task": "Lead says: BOB SECRET"},
        )
        cron = m.AgentRun(
            tenant_id=tenant,
            agent_id=agent_id,
            source="cron",
            state="done",
            context={"task": "check inbox", "output": "2 new"},
        )
        db.add_all([bob_run, sub_run, cron])
        await db.flush()
        return bob_run.id, sub_run.id, cron.id


def _run_ids(body: dict[str, Any]) -> set[str]:
    return {item["run"]["id"] for item in body["items"] if item["run"] is not None}


async def test_all_runs_needs_manage_rights(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        admin = await c.get(
            f"/api/v1/agents/{agent_id}/live?allRuns=true", headers=_h(tenant, "admin", "org_admin")
        )
        assert admin.status_code == 200, admin.text
        assert admin.json()["mayViewAllRuns"] is True
        viewer = await c.get(
            f"/api/v1/agents/{agent_id}/live?allRuns=true", headers=_h(tenant, "aud", "auditor")
        )
        assert viewer.status_code == 403
        assert "All runs needs the right to manage this agent" in viewer.text
        plain = await c.get(f"/api/v1/agents/{agent_id}/live", headers=_h(tenant, "aud", "auditor"))
        assert plain.status_code == 200, plain.text
        assert plain.json()["mayViewAllRuns"] is False


async def test_the_caller_must_reach_the_agent(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        r = await c.get(f"/api/v1/agents/{agent_id}/live", headers=_h(tenant, "emp", "member"))
        assert r.status_code == 404
        missing = await c.get(
            f"/api/v1/agents/{uuid.uuid4()}/live", headers=_h(tenant, "admin", "org_admin")
        )
        assert missing.status_code == 404


async def test_a_colleagues_chat_is_absent_and_all_runs_shows_no_words(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    bob_run, sub_run, cron = await _bobs_chat_and_a_schedule(app_session, tenant, agent_id)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/agents/{agent_id}/live"
        plain = await c.get(url, headers=_h(tenant, "admin", "org_admin"))
        assert plain.status_code == 200, plain.text
        assert _run_ids(plain.json()) == {str(cron)}
        everything = await c.get(f"{url}?allRuns=true", headers=_h(tenant, "admin", "org_admin"))
        assert everything.status_code == 200, everything.text
    body = everything.json()
    assert _run_ids(body) == {str(cron), str(bob_run), str(sub_run)}
    by_id = {i["run"]["id"]: i["run"] for i in body["items"] if i["run"]}
    # Steps and results, yes; who started it, yes.
    assert by_id[str(bob_run)]["output"] == "the answer"
    assert by_id[str(bob_run)]["steps"] == 2
    assert by_id[str(bob_run)]["startedBy"] == "Bob"
    # His words, his task text, his attachment: nowhere on the wire.
    for forbidden in ("BOB SECRET", "bob-payslip", "task", "context"):
        assert forbidden not in everything.text
        assert forbidden not in plain.text


async def test_the_members_turns_page_back_with_a_cursor(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/agents/{agent_id}/live"
        headers = _h(tenant, "admin", "org_admin")
        first = (await c.get(url, headers=headers)).json()
        session_id = uuid.UUID(first["sessionId"])
        assert first["items"] == [] and first["nextBefore"] is None
        async with app_session(tenant) as db:
            base = dt.datetime(2026, 11, 1, tzinfo=dt.UTC)
            for i in range(3):
                db.add(
                    m.ChatMessage(
                        tenant_id=tenant,
                        session_id=session_id,
                        role="user",
                        content=f"m{i}",
                        created_at=base + dt.timedelta(minutes=i),
                    )
                )
        page = (await c.get(f"{url}?limit=2", headers=headers)).json()
        assert page["sessionId"] == str(session_id)
        assert [i["message"]["content"] for i in page["items"]] == ["m1", "m2"]
        assert page["nextBefore"]
        older = await c.get(url, params={"limit": 2, "before": page["nextBefore"]}, headers=headers)
        assert older.status_code == 200, older.text
        assert [i["message"]["content"] for i in older.json()["items"]] == ["m0"]
        assert older.json()["nextBefore"] is None


_MARK = "ZEBRA-7731"


def _leaky_context(chat_ctx: dict[str, Any]) -> dict[str, Any]:
    """Every place a colleague's words can hide in a run's context."""
    return {
        **chat_ctx,
        "task": f"User: {_MARK} task",
        "output": "final answer",
        "steps": 1,
        "toolCalls": [
            {
                "tool": "send_mail",
                "arguments": {"body": f"{_MARK} in args"},
                "result": f"{_MARK} in result",
                "step": 1,
                "connection": f"{_MARK}-conn",
                "state": "done",
                "durationMs": 12,
                "startedAt": "2026-11-01T00:00:00+00:00",
            }
        ],
        "stepTimings": [{"step": 1, "step_wall_ms": 40, "reasoning": f"{_MARK} in reasoning"}],
        "pending_question": f"{_MARK} question",
        "rendered_components": [{"component_key": "table", "props": {"title": f"{_MARK} card"}}],
        "transcript": [{"role": "user", "content": f"{_MARK} transcript"}],
        GIVEN_KEY: "nothing",
    }


async def test_a_colleagues_runs_carry_only_step_labels_and_the_result(
    app_session: AppSessionFactory,
) -> None:
    """Ruling 15: under "All runs" a colleague's run -- chat, delegated from
    his chat, or started by his hand -- shows step labels (tool, step, state,
    duration) and the final result. Nothing else, anywhere in the body."""
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with app_session(tenant) as db:
        bob = m.OrgMember(
            tenant_id=tenant, subject="bob", subject_uuid=uuid.uuid4(), display_name="Bob"
        )
        db.add(bob)
        await db.flush()
        session = m.ChatSession(tenant_id=tenant, agent_id=agent_id, member_id=bob.id)
        db.add(session)
        await db.flush()
        chat_ctx = {"chat_session_id": str(session.id), "originating_operator": "bob"}
        runs = [
            m.AgentRun(
                tenant_id=tenant,
                agent_id=agent_id,
                source=source,
                state="running",
                context=_leaky_context(ctx),
            )
            for source, ctx in (
                ("chat", chat_ctx),
                ("delegation", chat_ctx),
                ("manual", {"originating_operator": "bob"}),
            )
        ]
        db.add_all(runs)
        await db.flush()
        for run in runs:
            db.add(
                m.RunInput(
                    tenant_id=tenant,
                    run_id=run.id,
                    author_member_id=bob.id,
                    text=f"{_MARK} steering",
                )
            )
        ids = {str(r.id) for r in runs}
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        url = f"/api/v1/agents/{agent_id}/live"
        plain = await c.get(url, headers=_h(tenant, "admin", "org_admin"))
        everything = await c.get(f"{url}?allRuns=true", headers=_h(tenant, "admin", "org_admin"))
    assert plain.status_code == 200 and everything.status_code == 200, everything.text
    assert _run_ids(plain.json()) == set()
    assert _run_ids(everything.json()) == ids
    assert _MARK not in plain.text
    assert _MARK not in everything.text
    for item in everything.json()["items"]:
        run = item["run"]
        assert run["output"] == "final answer"
        assert run["toolCalls"] == [
            {"tool": "send_mail", "step": 1, "state": "done", "durationMs": 12}
        ]
        assert run["stepTimings"] == [{"step": 1, "stepWallMs": 40}]
        assert run["redacted"] is True
        assert run["renderedComponents"] == []
        assert run["thing"] is None


async def test_an_autonomous_run_keeps_its_full_steps(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with app_session(tenant) as db:
        db.add(
            m.AgentRun(
                tenant_id=tenant,
                agent_id=agent_id,
                source="cron",
                state="done",
                context={
                    "toolCalls": [{"tool": "t", "arguments": {"q": "x"}, "step": 1}],
                },
            )
        )
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (
            await c.get(f"/api/v1/agents/{agent_id}/live", headers=_h(tenant, "aud", "auditor"))
        ).json()
    [item] = body["items"]
    assert item["run"]["toolCalls"][0]["arguments"] == {"q": "x"}


async def test_my_own_runs_are_not_redacted_and_keep_their_cards(
    app_session: AppSessionFactory,
) -> None:
    """A run of mine, or an autonomous one, is never `redacted`, and carries
    the cards it rendered, so they outlive the live socket."""
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    async with app_session(tenant) as db:
        db.add(
            m.AgentRun(
                tenant_id=tenant,
                agent_id=agent_id,
                source="cron",
                state="done",
                context={
                    "rendered_components": [
                        {"component_key": "table", "props": {"title": "Inbox"}}
                    ],
                },
            )
        )
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        body = (
            await c.get(f"/api/v1/agents/{agent_id}/live", headers=_h(tenant, "aud", "auditor"))
        ).json()
    [item] = body["items"]
    assert item["run"]["redacted"] is False
    assert item["run"]["trigger"] == {
        "kind": "cron",
        "label": None,
        "timezone": None,
        "delegatorIsAssistant": False,
    }
    assert item["run"]["renderedComponents"] == [
        {"componentKey": "table", "props": {"title": "Inbox"}}
    ]


async def test_the_agents_own_runs_need_run_reach(app_session: AppSessionFactory) -> None:
    """A seat reaches the agent and its Live tab, but the agent's scheduled
    runs are run reads (`run:view`, run reach): absent for a plain member with
    a seat, shown to an auditor who reads every agent's runs."""
    tenant = uuid.uuid4()
    agent_id = await _agent(app_session, tenant)
    _bob_run, _sub_run, cron_id = await _bobs_chat_and_a_schedule(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        sam = m.OrgMember(tenant_id=tenant, subject="sam", subject_uuid=uuid.uuid4())
        db.add(sam)
        await db.flush()
        db.add(
            m.OrgMemberDepartment(
                tenant_id=tenant,
                member_id=sam.id,
                department_id=agent.department_id,
                seat_role="dept_viewer",
                agent_manage=True,
            )
        )
    app = create_app()
    url = f"/api/v1/agents/{agent_id}/live"
    async with LifespanManager(app), _client(app) as c:
        seated = await c.get(url, headers=_h(tenant, "sam", "member"))
        assert seated.status_code == 200, seated.text
        assert str(cron_id) not in _run_ids(seated.json())
        # Managing the agent is not enough for "All runs" without run reach.
        assert seated.json()["mayViewAllRuns"] is False
        refused = await c.get(f"{url}?allRuns=true", headers=_h(tenant, "sam", "member"))
        assert refused.status_code == 403
        auditor = await c.get(url, headers=_h(tenant, "aud", "auditor"))
        assert auditor.status_code == 200, auditor.text
        assert str(cron_id) in _run_ids(auditor.json())
