"""Whose Oscar chat it is, is told by the member's id -- never by a sign-in name.

A sign-in name is unique among LIVE members only: a removed member's name can
be given to somebody else. The matrix below asks every scenario on each surface
that shows a run's content (`_seen`), then the doors that once let a
colleague's text through beside them (`oc8.copilot.privacy`).
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.control_tools import execute_control_tool
from oc8.agent.run_files import RunFiles
from oc8.api.v1.agents import _agent_detail_dto
from oc8.approvals import service as approvals
from oc8.audit import append_event
from oc8.auth import get_identity_provider
from oc8.authz.pdp import Decision, Effect
from oc8.authz.scope import scope_for_member
from oc8.chat.audience import extra_readers, session_audience, use_extra_readers
from oc8.chat.port import search_candidates, session_access
from oc8.copilot.responsibilities import close_responsibility
from oc8.modelrouter import ToolCall
from oc8.notifications.events import on_approval_decided
from oc8.realtime import bus as bus_module
from oc8.storage import s3
from tests.api.test_oscar_chats_are_private import _SECRET, _card, _Chat, _chat, _http, _member
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

_ALL = {"runs", "run", "files", "audit", "tasks", "cards"}


def _as(tenant: uuid.UUID, subject: str, role: str = "org_admin") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role=role)
    return {"Authorization": f"Bearer {token}"}


async def _with_traces(app_session: AppSessionFactory, chat: _Chat) -> None:
    """A held card and an audit line of the chat's run."""
    await _card(app_session, chat)
    async with app_session(chat.tenant) as db:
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
        )


async def _seen(c: AsyncClient, chat: _Chat, subject: str) -> set[str]:
    """The surfaces on which an admin signed in as `subject` sees the run."""
    h = _as(chat.tenant, subject)

    async def get(path: str, **params: str) -> Any:
        r = await c.get(f"/api/v1{path}", params=params, headers=h)
        assert r.status_code == 200, (path, r.text)
        return r.json()

    seen: set[str] = set()
    if str(chat.run) in {r["id"] for r in await get("/runs")}:
        seen.add("runs")
    if (await c.get(f"/api/v1/runs/{chat.run}", headers=h)).status_code == 200:
        seen.add("run")
    if (await c.get(f"/api/v1/files/{chat.file}/status", headers=h)).status_code == 200:
        seen.add("files")
    (event,) = (await get("/audit", run_id=str(chat.run)))["events"]
    if "arguments" in event["resource"]:
        seen.add("audit")
    if str(chat.task) in {t["id"] for t in await get("/tasks")}:
        seen.add("tasks")
    (card,) = await get("/approvals")
    if card["runId"] or card["taskTitle"]:
        seen.add("cards")
    return seen


async def _remove(c: AsyncClient, app_session: AppSessionFactory, chat: _Chat) -> None:
    async with app_session(chat.tenant) as db:
        gone = (await _member(db, chat.tenant, chat.owner)).id
    r = await c.delete(f"/api/v1/members/{gone}", headers=_as(chat.tenant, "boss"))
    assert r.status_code in (200, 204), r.text
    async with app_session(chat.tenant) as db:
        # A sign-in counts from the second after the removal.
        row = await db.get_one(m.OrgMember, gone)
        assert row.deleted_at is not None
        row.deleted_at -= dt.timedelta(seconds=2)


async def _rename(
    c: AsyncClient, app_session: AppSessionFactory, tenant: uuid.UUID, old: str, new: str
) -> None:
    async with app_session(tenant) as db:
        row = (
            await db.execute(
                select(m.OrgMember).where(
                    m.OrgMember.subject == old, m.OrgMember.deleted_at.is_(None)
                )
            )
        ).scalar_one()
        member_id = row.id
    r = await c.put(
        f"/api/v1/members/{member_id}/subject",
        json={"subject": new},
        headers=_as(tenant, "root"),
    )
    assert r.status_code == 200, r.text


async def _set_context(app_session: AppSessionFactory, chat: _Chat, **changes: Any) -> None:
    async with app_session(chat.tenant) as db:
        run = await db.get(m.AgentRun, chat.run)
        assert run is not None
        context = {**run.context, **changes}
        run.context = {k: v for k, v in context.items() if v is not None}


async def _delete_session(app_session: AppSessionFactory, chat: _Chat) -> None:
    async with app_session(chat.tenant) as db:
        await db.delete(await db.get(m.ChatSession, chat.session))


async def test_a_new_member_at_a_removed_members_address_sees_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        assert await _seen(c, chat, "mona") == _ALL
        await _remove(c, app_session, chat)
        assert await _seen(c, chat, "mona") == set()


async def test_the_freed_name_opens_no_other_door_either(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Steering, a file an agent picks up, and the note of a decision."""
    async with _http() as c:
        chat = await _chat(app_session, c, state="running")
        card_id = await _card(app_session, chat)
        await _remove(c, app_session, chat)
        new = _as(chat.tenant, "mona")
        assert (await c.get("/api/v1/chat/sessions", headers=new)).status_code == 200
        fresh = await _chat(app_session, c, tenant=chat.tenant, owner="nobody")
        for method, path, body in (
            ("GET", f"/api/v1/runs/{chat.run}/steering", None),
            ("POST", f"/api/v1/runs/{chat.run}/inputs", {"text": "hi", "delivery": "steer"}),
            ("POST", f"/api/v1/runs/{chat.run}/stop", None),
        ):
            r = await c.request(method, path, json=body, headers=new)
            assert r.status_code == 404, (path, r.text)
    async with app_session(chat.tenant) as db:
        rows = await db.execute(select(m.OrgMember).where(m.OrgMember.subject == "mona"))
        (mona,) = [r for r in rows.scalars() if r.deleted_at is None]
        # A run of the new member's own chat names the same person.
        session = await db.get(m.ChatSession, fresh.session)
        run = await db.get(m.AgentRun, fresh.run)
        assert session is not None and run is not None
        session.member_id = mona.id
        run.context = {**run.context, "originating_operator": "mona"}
        await db.flush()
        files = RunFiles(tenant_id=chat.tenant, agent_id=chat.assistant, run_id=fresh.run)
        assert await files.find_by_id(db, str(fresh.file)) is not None
        assert await files.find_by_id(db, str(chat.file)) is None

        card = await db.get(m.ApprovalRequest, card_id)
        session = await db.get(m.ChatSession, chat.session)
        assert card is not None and session is not None
        await db.delete(session)  # the name is all that is left on the run
        card.status = "approved"
        await db.flush()
        await on_approval_decided(db, card)
        told = await db.execute(
            select(m.MemberNotification).where(m.MemberNotification.member_id == mona.id)
        )
        assert told.scalars().all() == []


async def test_an_admin_renamed_to_a_freed_name_sees_nothing(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        await _remove(c, app_session, chat)
        await _rename(c, app_session, chat.tenant, "boss", "mona")
        assert await _seen(c, chat, "mona") == set()


async def test_a_renamed_member_keeps_their_own(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        await _rename(c, app_session, chat.tenant, "mona", "monika")
        assert await _seen(c, chat, "monika") == _ALL
        assert await _seen(c, chat, "boss") == set()


async def test_a_deleted_chat_does_not_pass_to_an_admin_who_once_replied(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        await _set_context(app_session, chat, originating_operator="boss")
        assert await _seen(c, chat, "boss") == set()
        await _delete_session(app_session, chat)
        assert await _seen(c, chat, "boss") == set()


async def test_a_deleted_chats_runs_are_nobodys(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        async with app_session(chat.tenant) as db:
            mona = await _member(db, chat.tenant, "mona")
        # Not even through the account the turn acted for.
        await _set_context(app_session, chat, on_behalf_of=str(mona.id))
        await _delete_session(app_session, chat)
        assert await _seen(c, chat, "mona") == set()
        assert await _seen(c, chat, "boss") == set()


async def test_a_temporary_chat_is_its_members_while_it_lasts(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c, temporary=True)
        await _with_traces(app_session, chat)
        assert await _seen(c, chat, "mona") == _ALL
        assert await _seen(c, chat, "boss") == set()
        await _delete_session(app_session, chat)
        assert await _seen(c, chat, "mona") == set()


async def test_a_run_of_no_chat_belongs_to_the_member_id_it_carries(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        await _with_traces(app_session, chat)
        async with app_session(chat.tenant) as db:
            mona, boss = [await _member(db, chat.tenant, s) for s in ("mona", "boss")]
            event = (await db.execute(select(m.AuditEvent))).scalars().all()[-1]
            assert event.resource["run_id"] == str(chat.run)
        await _delete_session(app_session, chat)
        await _set_context(app_session, chat, chat_session_id=None, reply_to_message_id=None)
        # A sign-in name alone establishes nobody.
        assert await _seen(c, chat, "mona") == set()
        await _set_context(app_session, chat, on_behalf_of=str(mona.id))
        assert {"runs", "run", "files", "cards"} <= await _seen(c, chat, "mona")
        assert await _seen(c, chat, "boss") == set()
        # Nor does an unreadable id, or a name that disagrees.
        await _set_context(app_session, chat, on_behalf_of="mona")
        assert await _seen(c, chat, "mona") == set()
        await _set_context(app_session, chat, on_behalf_of=str(boss.id))
        assert await _seen(c, chat, "mona") == set()


async def test_a_decision_after_the_chat_is_deleted_works_for_nobody(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    """Its follow-up names no chat, so whose it is hangs on the member id it is
    given -- which must not be looked up by the name left on the asking run."""
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            mona = await _member(db, chat.tenant, "mona")
        for deleted, whose in ((False, str(mona.id)), (True, None)):
            card_id = await _card(app_session, chat)
            await _set_context(app_session, chat, for_member=str(mona.id))
            if deleted:
                await _set_context(app_session, chat, originating_operator="boss")
                await _delete_session(app_session, chat)
            r = await c.post(
                f"/api/v1/approvals/{card_id}/decision",
                json={"decision": "approve"},
                headers=_as(chat.tenant, "boss"),
            )
            assert r.status_code == 200, r.text
            async with app_session(chat.tenant) as db:
                followup = (
                    await db.execute(
                        select(m.AgentRun).where(
                            m.AgentRun.idempotency_key == f"decision:{card_id}"
                        )
                    )
                ).scalar_one()
                assert followup.context.get("on_behalf_of") == whose


async def test_whoever_starts_oscar_by_hand_sees_that_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        started = await c.post(
            f"/api/v1/agents/{chat.assistant}/run",
            json={"task": "hello"},
            headers=_as(chat.tenant, "boss"),
        )
        assert started.status_code == 200, started.text
        path = f"/api/v1/runs/{started.json()['id']}"
        assert (await c.get(path, headers=_as(chat.tenant, "boss"))).status_code == 200
        assert (await c.get(path, headers=_as(chat.tenant, "mona"))).status_code == 404


async def test_the_scope_carries_the_live_members_id(app_session: AppSessionFactory) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
    async with app_session(chat.tenant) as db:
        mona = await _member(db, chat.tenant, "mona")
        assert (await scope_for_member(db, mona)).member_id == mona.id


# -- The doors beside the matrix ----------------------------------------------


async def test_the_plugin_task_route_is_for_plugins_and_never_oscars(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            other = m.Task(
                tenant_id=chat.tenant, department_id=uuid.uuid4(), title="t", state="backlog"
            )
            db.add(other)
            await db.flush()
            other_id = other.id
        plugin = {
            "Authorization": "Bearer "
            + get_identity_provider().mint(
                tenant_id=chat.tenant,
                subject="plugin:p1",
                role="plugin",
                kind="plugin",
                scopes=["api:tasks.read"],
            )
        }
        path = "/api/v1/capas/internal/tasks"
        for headers in (_as(chat.tenant, "boss"), _as(chat.tenant, "mona", "member")):
            for task_id in (chat.task, other_id):
                r = await c.get(f"{path}/{task_id}", headers=headers)
                assert r.status_code == 403, r.text
                assert _SECRET not in r.text
        assert (await c.get(f"{path}/{chat.task}", headers=plugin)).status_code == 404
        assert (await c.get(f"{path}/{other_id}", headers=plugin)).status_code == 200


class _Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def publish_event(self, _t: Any, type_: str, data: Any, *, source: str) -> None:
        self.events.append((type_, data))

    async def publish_member_event(
        self, _t: Any, _members: Any, type_: str, data: Any, *, source: str
    ) -> None: ...


async def test_a_card_of_oscars_is_announced_by_its_ids_only(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
    bus = _Bus()
    monkeypatch.setattr(bus_module, "get_event_bus", lambda: bus)
    async with app_session(chat.tenant) as db:
        oscar = await db.get(m.Agent, chat.assistant)
        dept = m.Department(tenant_id=chat.tenant, name="Sales", frame={})
        db.add(dept)
        await db.flush()
        nora = m.Agent(tenant_id=chat.tenant, department_id=dept.id, name="Nora")
        db.add(nora)
        await db.flush()
        assert oscar is not None
        for agent in (oscar, nora):
            await execute_control_tool(
                db,
                tc=ToolCall(
                    id="1",
                    name="request_decision",
                    arguments={"question": f"{_SECRET}?", "context": _SECRET},
                ),
                agent=agent,
                tenant_id=chat.tenant,
                task=await db.get(m.Task, chat.task),
                run_id=chat.run,
                decision=Decision(Effect.ALLOW),
                assigned_skills=[],
                active_skills=[],
                mcp_conn=None,
                originating_operator="mona",
            )
        created = [d for t, d in bus.events if t == "approval.created"]
        assert set(created[0]) == {"approval_id", "agent_id"}
        assert created[1]["detail"] == _SECRET  # an ordinary agent's stays as it was
        # A held call takes the envelope `publish_created` builds itself.
        bus.events.clear()
        held = await approvals.raise_approval(
            db,
            tenant_id=chat.tenant,
            agent_id=chat.assistant,
            task_id=chat.task,
            action_type="tool_send",
            title=_SECRET,
            detail=_SECRET,
            department_id=oscar.department_id,
            payload={"run_id": str(chat.run)},
        )
        await approvals.publish_created(db, held)
        await approvals.publish_updated(db, held)
        await approvals.expire_approval(db, held)
    assert [t for t, _ in bus.events] == [
        "approval.created",
        "approval.updated",
        "approval.decided",
    ]
    assert _SECRET not in str(bus.events)


async def _held_with_files(app_session: AppSessionFactory, chat: _Chat) -> dict[str, uuid.UUID]:
    """A held call of the chat's run that lists `listed` and its `page`."""
    async with app_session(chat.tenant) as db:
        ids: dict[str, uuid.UUID] = {"unlisted": chat.file}
        for key, name, mime in (
            ("listed", "offer.pdf", "application/pdf"),
            ("page", "offer-1.png", "image/png"),
        ):
            row = m.FileAttachment(
                tenant_id=chat.tenant,
                owner_type="agent_run",
                owner_id=chat.run,
                filename=name,
                content_type=mime,
                size_bytes=3,
                bucket_key=f"{chat.tenant}/{chat.run}/{name}",
            )
            db.add(row)
            await db.flush()
            ids[key] = row.id
        oscar = await db.get(m.Agent, chat.assistant)
        assert oscar is not None
        card = m.ApprovalRequest(
            tenant_id=chat.tenant,
            agent_id=chat.assistant,
            department_id=oscar.department_id,
            action_type="tool_send",
            title="Send the offer?",
            status="pending",
            payload={
                "run_id": str(chat.run),
                "files": [
                    {"file_id": str(ids["listed"]), "name": "offer.pdf", "resolved": True},
                    # Never listed as a file, so never opened through the card.
                    {"reference": str(chat.file), "file_id": str(chat.file), "resolved": False},
                ],
                "previews": {str(ids["listed"]): [str(ids["page"])]},
            },
        )
        db.add(card)
        await db.flush()
        ids["card"] = card.id
        return ids


async def test_who_decides_a_card_opens_what_it_lists_and_nothing_else(
    app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stored(_key: str) -> bytes:
        return b"\x89PNG\r\n\x1a\nx"

    monkeypatch.setattr(s3, "get_object", stored)
    async with _http() as c:
        chat = await _chat(app_session, c)
        ids = await _held_with_files(app_session, chat)
        async with app_session(chat.tenant) as db:
            await c.get("/api/v1/chat/sessions", headers=_as(chat.tenant, "app", "member"))
            await c.get("/api/v1/chat/sessions", headers=_as(chat.tenant, "eve", "member"))
            oscar = await db.get(m.Agent, chat.assistant)
            app = await _member(db, chat.tenant, "app")
            assert oscar is not None
            seat = m.OrgMemberDepartment(
                tenant_id=chat.tenant,
                member_id=app.id,
                department_id=oscar.department_id,
                seat_role="dept_approver",
            )
            db.add(seat)
            await db.flush()
            seat_id = seat.id
        boss, approver = _as(chat.tenant, "boss"), _as(chat.tenant, "app", "member")
        base = "/api/v1/files"
        for headers in (boss, approver):
            for path in (
                f"{ids['listed']}",
                f"{ids['listed']}/status",
                f"{ids['page']}",
                f"{ids['page']}/preview",
            ):
                r = await c.get(f"{base}/{path}", headers=headers)
                assert r.status_code == 200, (path, r.text)
            assert (await c.get(f"{base}/{ids['unlisted']}", headers=headers)).status_code == 404
            assert (await c.get(f"/api/v1/runs/{chat.run}", headers=headers)).status_code in (
                403,
                404,
            )
            # Opening is reading: the file is not theirs to delete.
            gone = await c.delete(f"{base}/{ids['listed']}", headers=headers)
            assert gone.status_code in (403, 404), gone.text
        # Nobody who may not decide it.
        r = await c.get(f"{base}/{ids['listed']}", headers=_as(chat.tenant, "eve", "member"))
        assert r.status_code == 404, r.text
        # Only for as long as they may see the card.
        async with app_session(chat.tenant) as db:
            await db.delete(await db.get(m.OrgMemberDepartment, seat_id))
        assert (await c.get(f"{base}/{ids['listed']}", headers=approver)).status_code == 404


async def test_a_member_without_a_seat_opens_the_files_of_their_own_runs_only(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
        other = await _chat(app_session, c, tenant=chat.tenant, owner="boss")
        async with app_session(chat.tenant) as db:
            dept = m.Department(tenant_id=chat.tenant, name="Sales", frame={})
            db.add(dept)
            await db.flush()
            nora = m.Agent(tenant_id=chat.tenant, department_id=dept.id, name="Nora")
            db.add(nora)
            await db.flush()
            manual = m.FileAttachment(
                tenant_id=chat.tenant,
                owner_type="agent_instructions",
                owner_id=nora.id,
                filename="manual.txt",
                content_type="text/plain",
                size_bytes=3,
                bucket_key="k",
            )
            db.add(manual)
            await db.flush()
            manual_id = manual.id
        mona = _as(chat.tenant, "mona", "member")
        own = await c.get(f"/api/v1/files/{chat.file}/status", headers=mona)
        assert own.status_code == 200, own.text
        for file_id in (other.file, manual_id, uuid.uuid4()):
            r = await c.get(f"/api/v1/files/{file_id}/status", headers=mona)
            assert r.status_code == 404, r.text
        assert (await c.get(f"/api/v1/agents/{nora.id}", headers=mona)).status_code == 403


async def _responsibility_events(app_session: AppSessionFactory, chat: _Chat) -> None:
    async with app_session(chat.tenant) as db:
        member = await _member(db, chat.tenant, chat.owner)
        row = m.Responsibility(
            tenant_id=chat.tenant,
            member_id=member.id,
            chat_session_id=chat.session,
            title=_SECRET,
            goal=_SECRET,
        )
        db.add(row)
        await db.flush()
        await close_responsibility(
            db,
            tenant_id=chat.tenant,
            member_id=member.id,
            responsibility_id=row.id,
            state="done",
            reason=_SECRET,
            # The member closed it: neither run, chat nor agent is named.
            actor_agent_id=None,
            member_subject=chat.owner,
        )


async def test_a_responsibilitys_reason_is_its_members(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        await _responsibility_events(app_session, foreign)
        await _responsibility_events(app_session, own)
        boss = _as(foreign.tenant, "boss")
        params = {"action": "copilot.responsibility_done"}
        listed = (await c.get("/api/v1/audit", params=params, headers=boss)).json()["events"]
        assert [e["reason"] for e in listed] == [_SECRET, None]  # newest (own) first
        assert set(listed[1]["resource"]) == {"responsibility_id", "member_id"}
        export = await c.get(
            "/api/v1/audit/export", params={"format": "jsonl", **params}, headers=boss
        )
        assert export.status_code == 200, export.text
        assert export.text.count(_SECRET) == 1


async def test_the_audit_shows_a_colleagues_event_by_an_allow_list(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    kept = {"tool": "odoo__search", "found": 3, "ok": True, "state": "done"}
    async with _http() as c:
        chat = await _chat(app_session, c)
        async with app_session(chat.tenant) as db:
            await append_event(
                db,
                tenant_id=chat.tenant,
                actor_type="agent",
                actor_id=chat.assistant,
                category="tool_action",
                action="something.new",
                resource={
                    **kept,
                    "run_id": str(chat.run),
                    "task_id": str(chat.task),
                    "a_key_nobody_thought_of": _SECRET,
                    "status": _SECRET,  # a known key, holding words
                    "ref_id": _SECRET,
                    "files": [_SECRET],
                    "count": {"nested": _SECRET},
                },
            )
        boss = _as(chat.tenant, "boss")
        params = {"action": "something.new"}
        (event,) = (await c.get("/api/v1/audit", params=params, headers=boss)).json()["events"]
        assert event["resource"] == {**kept, "run_id": str(chat.run), "task_id": str(chat.task)}
        export = await c.get(
            "/api/v1/audit/export", params={"format": "jsonl", **params}, headers=boss
        )
        assert _SECRET not in export.text


async def test_an_edition_adds_no_reader_to_a_chat_with_oscar(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        chat = await _chat(app_session, c)
    async with app_session(chat.tenant) as db:
        mona, boss = [await _member(db, chat.tenant, s) for s in ("mona", "boss")]
        boss.last_token_role = "org_admin"
        session = await db.get(m.ChatSession, chat.session)
        assert session is not None

        async def everybody(_db: Any, _session: m.ChatSession) -> list[uuid.UUID]:
            return [mona.id, boss.id]

        with use_extra_readers(everybody):
            assert await extra_readers(db, session=session) == []
            assert boss.id not in await session_audience(db, session=session)
            access = await session_access(db, member=boss, session=session, token_role="org_admin")
            assert access is None
            assert await search_candidates(db, member=boss) == []


async def test_oscars_detail_names_only_the_readers_own_run(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        own = await _chat(app_session, c, owner="boss", state="running")
        await _chat(app_session, c, tenant=own.tenant, state="running")
    async with app_session(own.tenant) as db:
        oscar = await db.get(m.Agent, own.assistant)
        run = await db.get(m.AgentRun, own.run)
        assert oscar is not None and run is not None
        scope = await scope_for_member(db, await _member(db, own.tenant, "boss"))
        mine = await _agent_detail_dto(db, oscar, reader_scope=scope)
        assert (mine.current_run_id, mine.current_run_state) == (str(own.run), "running")
        # What a write answers with names no reader, so it names no chat.
        assert (await _agent_detail_dto(db, oscar, reader_scope=None)).current_run_id is None
        run.state = "done"
        await db.flush()
        after = await _agent_detail_dto(db, oscar, reader_scope=scope)
        assert (after.current_run_id, after.current_run_state) == (None, None)


async def test_the_department_board_leaves_the_chat_out(
    app_session: AppSessionFactory, redis_url: str
) -> None:
    async with _http() as c:
        foreign = await _chat(app_session, c)
        own = await _chat(app_session, c, tenant=foreign.tenant, owner="boss")
        async with app_session(foreign.tenant) as db:
            dept = m.Department(tenant_id=foreign.tenant, name="Sales", frame={})
            db.add(dept)
            await db.flush()
            department_id = dept.id
            for task_id in (foreign.task, own.task):
                task = await db.get(m.Task, task_id)
                assert task is not None
                task.department_id = department_id
        r = await c.get(
            f"/api/v1/departments/{department_id}/board", headers=_as(foreign.tenant, "boss")
        )
    assert r.status_code == 200, r.text
    assert str(own.task) in r.text
    assert str(foreign.task) not in r.text
