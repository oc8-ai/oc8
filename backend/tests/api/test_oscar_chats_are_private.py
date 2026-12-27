"""Nobody but the member reads their chats with Oscar -- no admin either.

Each member's chats with the tenant Assistant ("Oscar") and the runs answering
them are that member's alone (`oc8.copilot.privacy`), chats from before the
rule included. Every door answers a colleague -- an org admin with
`copilot:manage` too -- as if the chat or the run did not exist; lists, counts
and queues leave it out; usage totals keep counting it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.agent.control_tools import execute_control_tool
from oc8.audit import append_event
from oc8.auth import get_identity_provider
from oc8.authz.authority import authority_for_member
from oc8.authz.pdp import Decision, Effect
from oc8.authz.scope import scope_for_member
from oc8.chat.context.base import viewer_for_member
from oc8.chat.context.objects import RunResolver
from oc8.chat.watch import may_watch_run
from oc8.main import create_app
from oc8.modelrouter import ToolCall
from oc8.notifications.events import clarification_addressees
from oc8.realtime import emit
from oc8.storage.attachment_access import member_may_open_attachment
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_SECRET = "mona's private words"


def _headers(tenant: uuid.UUID, subject: str) -> dict[str, str]:
    role = "org_admin" if subject == "boss" else "member"
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


@asynccontextmanager
async def _http() -> AsyncIterator[AsyncClient]:
    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield c


@dataclass(frozen=True)
class _Chat:
    """One existing Oscar chat with one finished turn."""

    tenant: uuid.UUID
    owner: str
    assistant: uuid.UUID
    session: uuid.UUID
    run: uuid.UUID
    task: uuid.UUID
    question: uuid.UUID
    answer: uuid.UUID
    file: uuid.UUID


async def _member(db: Any, tenant: uuid.UUID, subject: str) -> m.OrgMember:
    row = (
        await db.execute(
            select(m.OrgMember).where(
                m.OrgMember.tenant_id == tenant,
                m.OrgMember.subject == subject,
                m.OrgMember.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    return row  # type: ignore[no-any-return]


async def _chat(
    app_session: AppSessionFactory,
    c: AsyncClient,
    *,
    tenant: uuid.UUID | None = None,
    owner: str = "mona",
    temporary: bool = False,
    state: str = "done",
) -> _Chat:
    tenant = tenant or uuid.uuid4()
    async with app_session(tenant) as db:
        assistant_id = (await get_or_create_assistant(db, tenant_id=tenant)).id
    for subject in {owner, "boss", "mona"}:
        r = await c.get("/api/v1/chat/sessions", headers=_headers(tenant, subject))
        assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        member = await _member(db, tenant, owner)
        assistant = await db.get(m.Agent, assistant_id)
        assert assistant is not None
        task = m.Task(
            tenant_id=tenant,
            department_id=assistant.department_id,
            assigned_agent_id=assistant_id,
            title=_SECRET,
            state="done",
        )
        db.add(task)
        await db.flush()
        session = m.ChatSession(
            tenant_id=tenant,
            agent_id=assistant_id,
            member_id=member.id,
            title=_SECRET,
            task_id=task.id,
            temporary=temporary,
        )
        db.add(session)
        await db.flush()
        question = m.ChatMessage(
            tenant_id=tenant, session_id=session.id, role="user", content=_SECRET
        )
        db.add(question)
        await db.flush()
        run = m.AgentRun(
            tenant_id=tenant,
            agent_id=assistant_id,
            task_id=task.id,
            state=state,
            source="chat",
            context={
                "task": _SECRET,
                "output": _SECRET,
                "chat_session_id": str(session.id),
                "originating_operator": owner,
                "reply_to_message_id": str(question.id),
                "toolCalls": [{"tool": "odoo__search", "arguments": {"q": _SECRET}}],
            },
        )
        db.add(run)
        await db.flush()
        answer = m.ChatMessage(
            tenant_id=tenant,
            session_id=session.id,
            role="assistant",
            content=_SECRET,
            run_id=run.id,
            parent_id=question.id,
        )
        db.add(answer)
        await db.flush()
        session.current_leaf_id = answer.id
        file = m.FileAttachment(
            tenant_id=tenant,
            owner_type="agent_run",
            owner_id=run.id,
            filename="private.txt",
            content_type="text/plain",
            size_bytes=3,
            bucket_key=f"{tenant}/{run.id}/private.txt",
            extracted_text=_SECRET,
        )
        db.add(file)
        await db.flush()
        return _Chat(
            tenant=tenant,
            owner=owner,
            assistant=assistant_id,
            session=session.id,
            run=run.id,
            task=task.id,
            question=question.id,
            answer=answer.id,
            file=file.id,
        )


@pytest.mark.parametrize("temporary", [False, True])
async def test_every_chat_route_answers_an_admin_with_not_found(
    app_session: AppSessionFactory, redis_url: str, temporary: bool
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c, temporary=temporary)
        base = f"/api/v1/chat/sessions/{chat.session}"
        calls: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", base, None),
            ("GET", f"{base}/messages", None),
            ("GET", f"{base}/export?format=md", None),
            ("GET", f"{base}/runs/{chat.run}", None),
            ("GET", f"{base}/models", None),
            ("PATCH", base, {"title": "x"}),
            ("POST", f"{base}/messages", {"message": "hi"}),
            ("POST", f"{base}/messages/{chat.question}/edit", {"content": "hi"}),
            ("POST", f"{base}/messages/{chat.answer}/regenerate", {}),
            ("POST", f"{base}/questions/{uuid.uuid4()}/answer", {"text": "yes"}),
            ("GET", f"/api/v1/runs/{chat.run}/steering", None),
            ("DELETE", base, None),
        ]
        for method, path, body in calls:
            r = await c.request(method, path, json=body, headers=_headers(chat.tenant, "boss"))
            assert r.status_code == 404, (method, path, r.text)
            assert _SECRET not in r.text
        for path in (base, f"{base}/messages", f"{base}/runs/{chat.run}"):
            own = await c.get(path, headers=_headers(chat.tenant, "mona"))
            assert own.status_code == 200, own.text


async def test_run_lists_and_the_run_itself_leave_it_out(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        boss = _headers(foreign.tenant, "boss")

        runs = await c.get("/api/v1/runs", headers=boss)
        assert [r["id"] for r in runs.json()] == [str(own.run)]
        history = (await c.get(f"/api/v1/agents/{own.assistant}/runs", headers=boss)).json()
        assert [r["id"] for r in history["items"]] == [str(own.run)]
        assert history["totalCount"] == 1
        files = await c.get(f"/api/v1/agents/{own.assistant}/workspace/files", headers=boss)
        assert [f["runId"] for f in files.json()["files"]] == [str(own.run)]
        live = await c.get(
            f"/api/v1/agents/{own.assistant}/live", params={"allRuns": "true"}, headers=boss
        )
        assert live.status_code == 200, live.text
        assert str(foreign.run) not in live.text

        assert (await c.get(f"/api/v1/runs/{own.run}", headers=boss)).status_code == 200
        for method, path, body in (
            ("GET", f"/api/v1/runs/{foreign.run}", None),
            ("POST", f"/api/v1/runs/{foreign.run}/message", {"body": "hi"}),
            ("POST", f"/api/v1/runs/{foreign.run}/answer", {"answer": "hi"}),
        ):
            r = await c.request(method, path, json=body, headers=boss)
            assert r.status_code == 404, (path, r.text)


async def test_a_run_of_a_deleted_chat_is_nobodys(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        async with app_session(foreign.tenant) as db:
            for sid in (foreign.session, own.session):
                await db.delete(await db.get(m.ChatSession, sid))
        boss = _headers(foreign.tenant, "boss")
        assert (await c.get(f"/api/v1/runs/{foreign.run}", headers=boss)).status_code == 404
        assert (await c.get(f"/api/v1/runs/{own.run}", headers=boss)).status_code == 404


async def test_an_emergency_stop_answers_without_content(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c, state="running")
        r = await c.post(f"/api/v1/runs/{chat.run}/cancel", headers=_headers(chat.tenant, "boss"))
    assert r.status_code == 200, r.text
    assert _SECRET not in r.text
    assert r.json()["toolCalls"] == []


async def test_a_run_delegated_to_an_ordinary_agent_stays_ordinary(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """It carries the chat's id, and it is that agent's run."""
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            dept = m.Department(tenant_id=chat.tenant, name="Sales", frame={})
            db.add(dept)
            await db.flush()
            agent = m.Agent(tenant_id=chat.tenant, department_id=dept.id, name="Nora")
            db.add(agent)
            await db.flush()
            run = m.AgentRun(
                tenant_id=chat.tenant,
                agent_id=agent.id,
                state="done",
                source="delegation",
                context={"chat_session_id": str(chat.session), "originating_operator": "mona"},
            )
            db.add(run)
            await db.flush()
            run_id = run.id
        r = await c.get(f"/api/v1/runs/{run_id}", headers=_headers(chat.tenant, "boss"))
    assert r.status_code == 200, r.text


async def test_the_activity_feed_leaves_oscar_out(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            db.add(
                m.ActivityEvent(
                    tenant_id=chat.tenant,
                    agent_id=chat.assistant,
                    status="success",
                    message=f"Oscar completed: {_SECRET}",
                )
            )
            db.add(
                m.ActivityEvent(
                    tenant_id=chat.tenant, agent_id=None, status="info", message="plain"
                )
            )
        for params in ({}, {"agentId": str(chat.assistant)}):
            r = await c.get(
                "/api/v1/activity", params=params, headers=_headers(chat.tenant, "boss")
            )
            assert r.status_code == 200, r.text
            assert _SECRET not in r.text
            assert [e["message"] for e in r.json()] == ([] if params else ["plain"])


async def test_task_boards_leave_the_chat_out(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        r = await c.get("/api/v1/tasks", headers=_headers(foreign.tenant, "boss"))
    assert r.status_code == 200, r.text
    assert [t["id"] for t in r.json()] == [str(own.task)]


async def _ask(app_session: AppSessionFactory, chat: _Chat) -> uuid.UUID:
    async with app_session(chat.tenant) as db:
        run = await db.get(m.AgentRun, chat.run)
        assert run is not None
        run.state = "waiting_for_input"
        row = m.Clarification(
            tenant_id=chat.tenant,
            run_id=chat.run,
            agent_id=chat.assistant,
            question=_SECRET,
            status="open",
        )
        db.add(row)
        await db.flush()
        return row.id


async def test_a_question_of_the_chat_is_asked_of_its_member_only(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        asked, own_asked = await _ask(app_session, foreign), await _ask(app_session, own)
        boss = _headers(foreign.tenant, "boss")
        listed = await c.get("/api/v1/clarifications", headers=boss)
        assert [q["id"] for q in listed.json()] == [str(own_asked)]
        r = await c.post(
            f"/api/v1/clarifications/{asked}/answer", json={"answer": "x"}, headers=boss
        )
        assert r.status_code == 404, r.text
    async with app_session(foreign.tenant) as db:
        run = await db.get(m.AgentRun, foreign.run)
        assert run is not None
        # A wake-up of the chat, not a turn: it takes the general door.
        run.source = "delegation"
        await db.flush()
        mona = await _member(db, foreign.tenant, "mona")
        assert await clarification_addressees(db, run, foreign.assistant) == [mona.id]


async def _card(app_session: AppSessionFactory, chat: _Chat) -> uuid.UUID:
    async with app_session(chat.tenant) as db:
        card = m.ApprovalRequest(
            tenant_id=chat.tenant,
            agent_id=chat.assistant,
            task_id=chat.task,
            action_type="decision",
            title="Send the offer?",
            detail="offer 42",
            status="pending",
            payload={"run_id": str(chat.run), "arguments": {"offer": 42}},
        )
        db.add(card)
        await db.flush()
        return card.id


async def test_a_held_call_is_decided_without_a_way_into_the_chat(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        card_id, own_card = await _card(app_session, foreign), await _card(app_session, own)
        boss = _headers(foreign.tenant, "boss")
        cards = {a["id"]: a for a in (await c.get("/api/v1/approvals", headers=boss)).json()}
        card = cards[str(card_id)]
        assert card["title"] == "Send the offer?"
        assert card["toolArguments"] == {"offer": 42}
        assert (card["runId"], card["taskId"], card["taskTitle"]) == (None, None, "")
        assert cards[str(own_card)]["runId"] == str(own.run)
        assert cards[str(own_card)]["taskTitle"] == _SECRET

        decided = await c.post(
            f"/api/v1/approvals/{card_id}/decision", json={"decision": "approve"}, headers=boss
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["runId"] is None
        assert decided.json()["taskId"] is None


async def test_the_audit_keeps_the_entry_and_drops_what_was_said(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        async with app_session(foreign.tenant) as db:
            for chat in (foreign, own):
                await append_event(
                    db,
                    tenant_id=chat.tenant,
                    actor_type="agent",
                    actor_id=chat.assistant,
                    category="tool_action",
                    action="tool.call:odoo__search",
                    resource={
                        "tool": "odoo__search",
                        "arguments": {"q": _SECRET},
                        "run_id": str(chat.run),
                        "chat_session_id": str(chat.session),
                    },
                    decision="allow",
                    reason=_SECRET,
                )
            # An admin's change to Oscar itself is configuration, not a chat.
            await append_event(
                db,
                tenant_id=foreign.tenant,
                actor_type="operator",
                actor_id=None,
                category="admin",
                action="agent.instructions.updated",
                resource={"agent_id": str(foreign.assistant), "after": "be brief"},
            )
        boss = _headers(foreign.tenant, "boss")
        r = await c.get("/api/v1/audit", params={"run_id": str(foreign.run)}, headers=boss)
        assert r.status_code == 200, r.text
        (entry,) = r.json()["events"]
        assert entry["action"] == "tool.call:odoo__search"
        assert "arguments" not in entry["resource"]
        assert entry["reason"] is None
        mine = await c.get("/api/v1/audit", params={"run_id": str(own.run)}, headers=boss)
        assert mine.json()["events"][0]["resource"]["arguments"] == {"q": _SECRET}
        export = await c.get(
            "/api/v1/audit/export",
            params={"format": "jsonl", "run_id": str(foreign.run)},
            headers=boss,
        )
        assert export.status_code == 200
        assert _SECRET not in export.text
        config = await c.get(
            "/api/v1/audit", params={"action": "agent.instructions.updated"}, headers=boss
        )
        assert config.json()["events"][0]["resource"]["after"] == "be brief"


def _proposed(chat: _Chat, member: uuid.UUID, **names: Any) -> dict[str, Any]:
    return {
        "category": "copilot",
        "action": "proposal.created",
        "resource": {"kind": "solution", "parts": [_SECRET], "member_id": str(member), **names},
    }


@pytest.mark.parametrize("names", ["everything", "run", "chat", "task", "member", "nothing"])
async def test_what_oscar_proposed_is_the_members_whoever_the_entry_says_did_it(
    app_session: AppSessionFactory, redis_url: str, names: str
) -> None:
    """Entries of the agent that name none, as older versions wrote them."""
    async with _http() as c:
        foreign = await _chat(app_session, c)
        named = {
            "everything": {"run_id": foreign.run, "chat_session_id": foreign.session},
            "run": {"run_id": foreign.run},
            "chat": {"session_id": foreign.session},
            "task": {"task_id": foreign.task},
        }.get(names, {})
        async with app_session(foreign.tenant) as db:
            mona = (await _member(db, foreign.tenant, "mona")).id
            entry = _proposed(foreign, mona, **{k: str(v) for k, v in named.items()})
            if names != "member":
                del entry["resource"]["member_id"]
            await append_event(
                db,
                tenant_id=foreign.tenant,
                actor_type="agent",
                actor_id=foreign.assistant if names == "everything" else None,
                **entry,
            )
        for path in ("audit", "audit/export?format=jsonl", "audit/export?format=csv"):
            boss = await c.get(f"/api/v1/{path}", headers=_headers(foreign.tenant, "boss"))
            assert boss.status_code == 200 and "proposal.created" in boss.text
            assert _SECRET not in boss.text, path
            token = get_identity_provider().mint(
                tenant_id=foreign.tenant, subject="mona", role="org_admin"
            )
            hers = await c.get(f"/api/v1/{path}", headers={"Authorization": f"Bearer {token}"})
            # Whose it is nobody can say of the last.
            assert (_SECRET in hers.text) is (names != "nothing"), path


_LOOKED = {"via": "copilot", "entity": _SECRET, "field": _SECRET}
_APPLIED = {"departments": {_SECRET: str(uuid.uuid4())}, "changes": [_SECRET]}


@pytest.mark.parametrize("chat_is_named", [True, False])
@pytest.mark.parametrize(
    ("action", "said"),
    [("agent.guardrail_setup_read", _LOOKED), ("solution.applied", _APPLIED)],
)
async def test_what_the_member_had_oscar_do_is_the_members(
    app_session: AppSessionFactory,
    redis_url: str,
    action: str,
    said: dict[str, Any],
    chat_is_named: bool,
) -> None:
    """The names in it are Oscar's words, though the member is its actor."""
    async with _http() as c:
        foreign = await _chat(app_session, c)
        async with app_session(foreign.tenant) as db:
            made = [str(uuid.uuid4())]
            chat = {"chat_session_id": str(foreign.session)} if chat_is_named else {}
            await append_event(
                db,
                tenant_id=foreign.tenant,
                actor_type="operator",
                actor_id=(await _member(db, foreign.tenant, "mona")).id,
                category="copilot",
                action=action,
                resource={**said, **chat, "agent_ids": made},
            )
        boss = await c.get("/api/v1/audit", headers=_headers(foreign.tenant, "boss"))
        [entry] = [e for e in boss.json()["events"] if e["action"] == action]
        assert _SECRET not in str(entry) and entry["resource"]["agent_ids"] == made
        token = get_identity_provider().mint(
            tenant_id=foreign.tenant, subject="mona", role="org_admin"
        )
        hers = await c.get("/api/v1/audit", headers={"Authorization": f"Bearer {token}"})
        assert _SECRET in hers.text


async def test_what_an_ordinary_agent_did_without_a_name_stays_as_it_is(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            nora = m.Agent(
                tenant_id=chat.tenant,
                department_id=(await db.get_one(m.Agent, chat.assistant)).department_id,
                name="Nora",
            )
            db.add(nora)
            await db.flush()
            run = m.AgentRun(tenant_id=chat.tenant, agent_id=nora.id, state="done", context={})
            db.add(run)
            await db.flush()
            await append_event(
                db,
                tenant_id=chat.tenant,
                actor_type="agent",
                actor_id=None,
                category="tool_action",
                action="tool.call:odoo__search",
                resource={"arguments": {"q": _SECRET}, "run_id": str(run.id)},
            )
        r = await c.get("/api/v1/audit", headers=_headers(chat.tenant, "boss"))
        assert _SECRET in r.text


async def test_files_pins_and_live_watching_follow_the_same_rule(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        r = await c.get(f"/api/v1/files/{chat.file}", headers=_headers(chat.tenant, "boss"))
        assert r.status_code == 404, r.text
        found = await c.get(
            "/api/v1/chat/context/search",
            params={"q": "private"},
            headers=_headers(chat.tenant, "boss"),
        )
        assert _SECRET not in found.text
    async with app_session(chat.tenant) as db:
        file = await db.get(m.FileAttachment, chat.file)
        assert file is not None
        for subject, role, allowed in (("boss", "org_admin", False), ("mona", "member", True)):
            member = await _member(db, chat.tenant, subject)
            assert (
                await may_watch_run(db, member=member, run_id=chat.run, token_role=role) is allowed
            )
            viewer = await viewer_for_member(db, member, token_role=role)
            resolver = RunResolver()
            pinned = await resolver.load(db, chat.tenant, str(chat.run))
            assert await resolver.authorize(db, viewer, pinned) is allowed
            if subject == "boss":
                assert not await member_may_open_attachment(
                    db,
                    member=member,
                    authority=await authority_for_member(db, member, token_role=role),
                    scope=await scope_for_member(db, member, token_role=role),
                    row=file,
                )


class _SpyBus:
    def __init__(self) -> None:
        self.tenant_wide: list[str] = []
        self.to_members: list[tuple[str, list[uuid.UUID]]] = []

    async def publish_event(self, _t: Any, type_: str, _d: Any, *, source: str) -> None:
        self.tenant_wide.append(type_)

    async def publish_member_event(
        self, _t: Any, members: Any, type_: str, _d: Any, *, source: str
    ) -> None:
        self.to_members.append((type_, list(members)))


async def test_what_oscar_says_live_reaches_the_member_alone(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
    bus = _SpyBus()
    monkeypatch.setattr(emit, "get_event_bus", lambda: bus)
    ids: dict[str, Any] = {"run_id": chat.run, "agent_id": chat.assistant}
    await emit.publish_run_token_delta(chat.tenant, text=_SECRET, **ids)
    await emit.publish_run_tool_call(chat.tenant, call={"tool": "x"}, **ids)
    await emit.publish_run_token_delta(
        chat.tenant, text=_SECRET, run_id=uuid.uuid4(), agent_id=chat.assistant
    )
    async with app_session(chat.tenant) as db:
        mona = await _member(db, chat.tenant, "mona")
        await emit.record_activity(
            db, tenant_id=chat.tenant, agent_id=chat.assistant, status="info", message=_SECRET
        )
    assert bus.tenant_wide == []
    assert bus.to_members == [("run.token_delta", [mona.id]), ("run.tool_call", [mona.id])]


async def test_usage_still_counts_oscar(app_session: AppSessionFactory, redis_url: str) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            db.add(
                m.TokenUsageRecord(
                    tenant_id=chat.tenant,
                    agent_id=chat.assistant,
                    provider="p",
                    model="x",
                    tokens_in=7,
                    tokens_out=5,
                    request_id=uuid.uuid4(),
                )
            )
        r = await c.get(
            "/api/v1/usage", params={"group_by": "agent"}, headers=_headers(chat.tenant, "boss")
        )
    assert r.status_code == 200, r.text
    (row,) = [u for u in r.json() if u["group"] == str(chat.assistant)]
    assert (row["tokensIn"], row["tokensOut"]) == (7, 5)
    assert _SECRET not in r.text


async def test_an_admins_old_reply_opens_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Admins could once write into a colleague's chat. A run such a reply
    started is part of that chat: its member's, not the admin's."""
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            run = await db.get(m.AgentRun, chat.run)
            assert run is not None
            run.context = {**run.context, "originating_operator": "boss"}
        boss, mona = _headers(chat.tenant, "boss"), _headers(chat.tenant, "mona")
        assert (await c.get(f"/api/v1/runs/{chat.run}", headers=boss)).status_code == 404
        own = await c.get(f"/api/v1/chat/sessions/{chat.session}/runs/{chat.run}", headers=mona)
        assert own.status_code == 200, own.text


async def test_the_member_opens_the_files_of_their_own_chat(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c, owner="boss")
        r = await c.get(f"/api/v1/files/{chat.file}/status", headers=_headers(chat.tenant, "boss"))
    assert r.status_code == 200, r.text


async def _read_file(db: Any, chat: _Chat, *, agent: m.Agent, run: m.AgentRun) -> str:
    outcome = await execute_control_tool(
        db,
        tc=ToolCall(id="1", name="read_run_file", arguments={"filename": "private.txt"}),
        agent=agent,
        tenant_id=chat.tenant,
        task=await db.get(m.Task, chat.task),
        run_id=run.id,
        decision=Decision(Effect.ALLOW),
        assigned_skills=[],
        active_skills=[],
        mcp_conn=None,
        originating_operator=None,
    )
    assert outcome is not None
    return str(outcome.output)


async def test_no_agent_reads_the_files_of_somebody_elses_chat(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        monas = await _chat(app_session, c)
        bosss = await _chat(app_session, c, tenant=monas.tenant, owner="boss")
    async with app_session(monas.tenant) as db:
        await db.delete(await db.get(m.FileAttachment, bosss.file))
        await db.flush()
        oscar = await db.get(m.Agent, monas.assistant)
        dept = m.Department(tenant_id=monas.tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=monas.tenant, department_id=dept.id, name="Nora")
        db.add(nora)
        await db.flush()

        async def run_of(agent: m.Agent, session: uuid.UUID | None) -> m.AgentRun:
            run = m.AgentRun(
                tenant_id=monas.tenant,
                agent_id=agent.id,
                state="running",
                source="chat" if session else "manual",
                context={"chat_session_id": str(session)} if session else {},
            )
            db.add(run)
            await db.flush()
            return run

        assert oscar is not None
        for agent, session, allowed in (
            (oscar, monas.session, True),
            (oscar, bosss.session, False),
            (nora, monas.session, True),  # delegated from that very chat
            (nora, bosss.session, False),
            (nora, None, False),
        ):
            seen = await _read_file(db, monas, agent=agent, run=await run_of(agent, session))
            assert (_SECRET in seen) is allowed, (agent.name, session, seen)


async def test_a_run_reads_its_own_files_whoever_it_is_for(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """A spilled tool result is read back by the run that spilled it, a run
    that names nobody included."""
    async with _http() as c:
        chat = await _chat(app_session, c)
    async with app_session(chat.tenant) as db:
        oscar, run = await db.get(m.Agent, chat.assistant), await db.get(m.AgentRun, chat.run)
        assert oscar is not None and run is not None
        run.context = {}
        await db.flush()
        assert _SECRET in await _read_file(db, chat, agent=oscar, run=run)
