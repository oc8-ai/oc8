"""The member's own `/copilot/*` API (design §7a, §9): profile, pause/resume,
responsibilities, follow-ups, notes and delegations. Every route serves only
the caller; a colleague's id is 404, never 403."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.auth import get_identity_provider
from oc8.authz.permissions import COPILOT_USE, RUN_START
from oc8.copilot.followups import schedule_followup
from oc8.copilot.responsibilities import open_responsibility
from oc8.main import create_app
from oc8.tenants.settings import change_settings
from tests.conftest import AppSessionFactory
from tests.copilot.helpers import once_in_an_hour


def _headers(tenant: uuid.UUID, subject: str = "op") -> dict[str, str]:
    token = get_identity_provider().mint(tenant_id=tenant, subject=subject, role="org_admin")
    return {"Authorization": f"Bearer {token}"}


def _client(app: object) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")  # type: ignore[arg-type]


async def _member_id(app_session: AppSessionFactory, tenant: uuid.UUID, subject: str) -> uuid.UUID:
    async with app_session(tenant) as db:
        found = await db.scalar(
            select(m.OrgMember.id).where(
                m.OrgMember.tenant_id == tenant, m.OrgMember.subject == subject
            )
        )
        assert found is not None
        return found


async def _seed_responsibility(
    app_session: AppSessionFactory, tenant: uuid.UUID, member_id: uuid.UUID, subject: str
) -> tuple[uuid.UUID, uuid.UUID]:
    """A responsibility plus its Copilot chat session, for `member_id`."""
    async with app_session(tenant) as db:
        assistant = await get_or_create_assistant(db, tenant_id=tenant)
        session = m.ChatSession(tenant_id=tenant, agent_id=assistant.id, member_id=member_id)
        db.add(session)
        await db.flush()
        r = await open_responsibility(
            db,
            tenant_id=tenant,
            member_id=member_id,
            chat_session_id=session.id,
            title="Watch the invoice",
            goal="Invoice 42 is paid",
            origin_channel=None,
            run_id=None,
            actor_agent_id=assistant.id,
            member_subject=subject,
        )
        return r.id, session.id


async def test_profile_get_creates_and_names_oscar(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        r = await c.get("/api/v1/copilot/profile", headers=_headers(tenant))
        assert r.status_code == 200, r.text
        assert r.json()["displayName"] == "Oscar"
        assert r.json()["status"] == "ready"

        # A name chosen before Oscar (or left by a missed migration) is never
        # what a person reads: Oscar is Oscar for everyone.
        async with app_session(tenant) as db:
            await db.execute(
                update(m.CopilotProfile)
                .where(m.CopilotProfile.tenant_id == tenant)
                .values(display_name="Alfred")
            )
        again = await c.get("/api/v1/copilot/profile", headers=_headers(tenant))
        assert again.status_code == 200, again.text
        assert again.json()["displayName"] == "Oscar"


async def test_profile_patch_refuses_name_and_avatar(app_session: AppSessionFactory) -> None:
    """Oscar's name and look are fixed: a client still sending them gets a
    clear 422 (an unknown field, as everywhere `extra="forbid"`), never a
    silent 200 that changed nothing."""
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        for body in (
            {"displayName": "Alfred"},
            {"avatar": {"shape": "star", "color": "teal"}},
            {"displayName": "Alfred", "avatar": {"shape": "star", "color": "teal"}},
            {},
        ):
            r = await c.patch("/api/v1/copilot/profile", json=body, headers=_headers(tenant))
            assert r.status_code == 422, (body, r.text)
        after = await c.get("/api/v1/copilot/profile", headers=_headers(tenant))
        assert after.json()["displayName"] == "Oscar"
        assert after.json()["avatar"] == {"shape": "round", "color": "indigo"}


async def _link(
    app_session: AppSessionFactory, tenant: uuid.UUID, member_id: uuid.UUID, channel: str
) -> None:
    async with app_session(tenant) as db:
        db.add(
            m.ApprovalChannelBinding(
                tenant_id=tenant,
                channel=channel,
                user_id=uuid.uuid4(),
                member_id=member_id,
                external_id=f"{channel}-{member_id}",
            )
        )


async def test_a_member_chooses_among_their_own_channels(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A colleague's channel is refused with the words an invented one gets."""
    monkeypatch.setattr(
        "oc8.api.v1.copilot_member.label_of",
        lambda channel: "Zz Messenger" if channel == "zz_unknown" else channel,
    )
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:

        async def patch(body: dict[str, object], who: str = "op") -> tuple[int, dict[str, object]]:
            r = await c.patch("/api/v1/copilot/profile", json=body, headers=_headers(tenant, who))
            return r.status_code, r.json()

        for who in ("op", "op2"):
            r = await c.get("/api/v1/copilot/profile", headers=_headers(tenant, who))
            assert (r.json()["channel"], r.json()["timezone"]) == (None, None)
        mine = await _member_id(app_session, tenant, "op")
        await _link(app_session, tenant, mine, "zz_unknown")
        await _link(app_session, tenant, await _member_id(app_session, tenant, "op2"), "zz_other")

        status, profile = await patch({"channel": "zz_unknown"})
        assert (status, profile["channel"]) == (200, "zz_unknown")
        assert profile["channelLabel"] == "Zz Messenger"
        refused = [await patch({"channel": name}) for name in ("zz_other", "zz_nobodys", "a\0")]
        assert refused == [(422, {"detail": "you have no messenger linked there"})] * 3

        # What is not sent stays as it is, null takes it back.
        status, profile = await patch({"timezone": "Europe/Lisbon"})
        assert (profile["channel"], profile["timezone"]) == ("zz_unknown", "Europe/Lisbon")
        for zone in ("Mars/Olympus", "", "../etc/passwd", "Europe", "x" * 500):
            assert (await patch({"timezone": zone}))[0] == 422, zone
        status, profile = await patch({"channel": None})
        assert (status, profile["channel"], profile["timezone"]) == (200, None, "Europe/Lisbon")
        assert profile["channelLabel"] is None
        status, profile = await patch({"timezone": None})
        assert (status, profile["timezone"]) == (200, None)

        r = await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op2"))
        assert (r.json()["channel"], r.json()["timezone"]) == (None, None)


async def test_pause_resume() -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        paused = await c.post("/api/v1/copilot/pause", headers=_headers(tenant))
        assert paused.status_code == 200, paused.text
        assert paused.json()["status"] == "paused"
        assert paused.json()["pausedAt"] is not None

        resumed = await c.post("/api/v1/copilot/resume", headers=_headers(tenant))
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["status"] == "ready"
        assert resumed.json()["pausedAt"] is None


async def test_responsibilities_are_member_scoped(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op"))
        member_a = await _member_id(app_session, tenant, "op")
        rid, _ = await _seed_responsibility(app_session, tenant, member_a, "op")

        mine = await c.get("/api/v1/copilot/responsibilities", headers=_headers(tenant, "op"))
        assert [r["id"] for r in mine.json()] == [str(rid)]
        assert mine.json()[0]["title"] == "Watch the invoice"

        other = _headers(tenant, "op2")
        theirs = await c.get("/api/v1/copilot/responsibilities", headers=other)
        assert theirs.status_code == 200, theirs.text
        assert theirs.json() == []
        patched = await c.patch(
            f"/api/v1/copilot/responsibilities/{rid}", json={"state": "paused"}, headers=other
        )
        assert patched.status_code == 404, patched.text
        closed = await c.patch(
            f"/api/v1/copilot/responsibilities/{rid}", json={"state": "done"}, headers=other
        )
        assert closed.status_code == 404, closed.text

        # The owner can still pause it, then close it; closing twice is a 422.
        ok = await c.patch(
            f"/api/v1/copilot/responsibilities/{rid}",
            json={"state": "paused"},
            headers=_headers(tenant, "op"),
        )
        assert ok.status_code == 200 and ok.json()["state"] == "paused", ok.text
        done = await c.patch(
            f"/api/v1/copilot/responsibilities/{rid}",
            json={"state": "done", "reason": "paid"},
            headers=_headers(tenant, "op"),
        )
        assert done.status_code == 200 and done.json()["state"] == "done", done.text
        again = await c.patch(
            f"/api/v1/copilot/responsibilities/{rid}",
            json={"state": "paused"},
            headers=_headers(tenant, "op"),
        )
        assert again.status_code == 422, again.text


async def test_end_schedule_disables_trigger(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant))
        member = await _member_id(app_session, tenant, "op")
        rid, _ = await _seed_responsibility(app_session, tenant, member, "op")
        async with app_session(tenant) as db:
            # A follow-up is only saved for a member whose ASSIGNED role grants
            # copilot:use; the token role alone is not enough.
            role = m.Role(tenant_id=tenant, name="copilot-users", kind="human")
            db.add(role)
            await db.flush()
            db.add(m.RolePermission(tenant_id=tenant, role_id=role.id, permission=COPILOT_USE))
            row = await db.get(m.OrgMember, member)
            assert row is not None
            row.role_id = role.id
            await db.flush()
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            trigger = await schedule_followup(
                db,
                tenant_id=tenant,
                member_id=member,
                responsibility_id=rid,
                assistant_id=assistant.id,
                spec=once_in_an_hour(),
                prompt="check",
                member_subject="op",
            )
            trigger_id = trigger.id

        listed = await c.get("/api/v1/copilot/followups", headers=_headers(tenant))
        assert listed.status_code == 200, listed.text
        assert listed.json()[0]["id"] == str(trigger_id)
        assert listed.json()[0]["responsibilityTitle"] == "Watch the invoice"

        foreign = await c.delete(
            f"/api/v1/copilot/followups/{trigger_id}", headers=_headers(tenant, "op2")
        )
        assert foreign.status_code == 404, foreign.text

        r = await c.delete(f"/api/v1/copilot/followups/{trigger_id}", headers=_headers(tenant))
        assert r.status_code == 204, r.text
        async with app_session(tenant) as db:
            row = await db.get(m.Trigger, trigger_id)
            assert row is not None
            assert row.enabled is False
        missing = await c.delete(
            f"/api/v1/copilot/followups/{uuid.uuid4()}", headers=_headers(tenant)
        )
        assert missing.status_code == 404, missing.text


async def test_notes_list_and_delete(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op"))
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op2"))
        member_a = await _member_id(app_session, tenant, "op")
        member_b = await _member_id(app_session, tenant, "op2")
        async with app_session(tenant) as db:
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=assistant.id)
            db.add(store)
            await db.flush()
            note_ids = {}
            for who, mid in (("a", member_a), ("b", member_b)):
                note = m.MemoryRecord(
                    tenant_id=tenant,
                    store_id=store.id,
                    content=f"note of {who}",
                    record_metadata={"member_id": str(mid)},
                    written_by=assistant.id,
                )
                db.add(note)
                await db.flush()
                note_ids[who] = note.id

        mine = await c.get("/api/v1/copilot/notes", headers=_headers(tenant, "op"))
        assert mine.status_code == 200, mine.text
        assert [n["content"] for n in mine.json()] == ["note of a"]

        foreign = await c.delete(
            f"/api/v1/copilot/notes/{note_ids['b']}", headers=_headers(tenant, "op")
        )
        assert foreign.status_code == 404, foreign.text
        ok = await c.delete(f"/api/v1/copilot/notes/{note_ids['a']}", headers=_headers(tenant))
        assert ok.status_code == 204, ok.text
        after = await c.get("/api/v1/copilot/notes", headers=_headers(tenant, "op"))
        assert after.json() == []
        theirs = await c.get("/api/v1/copilot/notes", headers=_headers(tenant, "op2"))
        assert [n["content"] for n in theirs.json()] == ["note of b"]


async def test_delegations_lists_runs_from_my_sessions_only(
    app_session: AppSessionFactory,
) -> None:
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op"))
        member_a = await _member_id(app_session, tenant, "op")
        _, session_id = await _seed_responsibility(app_session, tenant, member_a, "op")
        async with app_session(tenant) as db:
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            dept = m.Department(tenant_id=tenant, name="Finance", frame={})
            db.add(dept)
            await db.flush()
            worker = m.Agent(tenant_id=tenant, department_id=dept.id, name="Ledger")
            db.add(worker)
            await db.flush()
            delegated = m.AgentRun(
                tenant_id=tenant,
                agent_id=worker.id,
                state="done",
                source="chat",
                context={"chat_session_id": str(session_id)},
            )
            copilot_own = m.AgentRun(
                tenant_id=tenant,
                agent_id=assistant.id,
                state="done",
                source="chat",
                context={"chat_session_id": str(session_id)},
            )
            db.add_all([delegated, copilot_own])
            await db.flush()
            delegated_id = delegated.id

        mine = await c.get("/api/v1/copilot/delegations", headers=_headers(tenant, "op"))
        assert mine.status_code == 200, mine.text
        assert [r["id"] for r in mine.json()] == [str(delegated_id)]

        # A stop only where the route behind it takes it, also without `run:control`.
        async with app_session(tenant) as db:
            run = await db.get_one(m.AgentRun, delegated_id)
            run.state = "running"
            worker = await db.get_one(m.Agent, run.agent_id)
            starter = m.Role(tenant_id=tenant, name="Runner", kind="human")
            db.add(starter)
            await db.flush()
            db.add_all(
                [
                    *(
                        m.RolePermission(tenant_id=tenant, role_id=starter.id, permission=p)
                        for p in (RUN_START, COPILOT_USE)
                    ),
                    m.OrgMemberDepartment(
                        tenant_id=tenant,
                        member_id=member_a,
                        department_id=worker.department_id,
                        seat_role="dept_viewer",
                    ),
                ]
            )
            starter_id = starter.id
        for role, door in (("org_admin", "cancel"), ("member", "stop")):
            if role == "member":
                async with app_session(tenant) as db:
                    (await db.get_one(m.OrgMember, member_a)).role_id = starter_id
            token = get_identity_provider().mint(tenant_id=tenant, subject="op", role=role)
            headers = {"Authorization": f"Bearer {token}"}
            listed = await c.get("/api/v1/copilot/delegations", headers=headers)
            assert [r["stopVia"] for r in listed.json()] == [door], listed.text
            stopped = await c.post(f"/api/v1/runs/{delegated_id}/{door}", headers=headers, json={})
            assert stopped.is_success, stopped.text

        theirs = await c.get("/api/v1/copilot/delegations", headers=_headers(tenant, "op2"))
        assert theirs.status_code == 200, theirs.text
        assert theirs.json() == []

        bad = await c.get("/api/v1/copilot/delegations?limit=0", headers=_headers(tenant))
        assert bad.status_code == 422


async def test_generic_agent_memory_delete_refuses_copilot_personal_notes(
    app_session: AppSessionFactory,
) -> None:
    """Personal notes go only through /copilot/notes; an admin's generic
    memory delete must not reach them, nor copy a Copilot note into the audit."""
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant, "op2"))
        member_b = await _member_id(app_session, tenant, "op2")
        async with app_session(tenant) as db:
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=assistant.id)
            db.add(store)
            await db.flush()
            personal = m.MemoryRecord(
                tenant_id=tenant, store_id=store.id, content="private of b",
                record_metadata={"member_id": str(member_b)}, written_by=assistant.id,
            )  # fmt: skip
            legacy = m.MemoryRecord(
                tenant_id=tenant, store_id=store.id, content="legacy untagged",
                record_metadata={}, written_by=assistant.id,
            )  # fmt: skip
            db.add_all([personal, legacy])
            await db.flush()
            assistant_id, personal_id, legacy_id = assistant.id, personal.id, legacy.id

        refused = await c.delete(
            f"/api/v1/agents/{assistant_id}/memory/{personal_id}", headers=_headers(tenant)
        )
        assert refused.status_code == 404, refused.text
        ok = await c.delete(
            f"/api/v1/agents/{assistant_id}/memory/{legacy_id}", headers=_headers(tenant)
        )
        assert ok.status_code == 204, ok.text
        async with app_session(tenant) as db:
            assert await db.get(m.MemoryRecord, personal_id) is not None
            events = (
                (
                    await db.execute(
                        select(m.AuditEvent).where(m.AuditEvent.action == "agent.memory.deleted")
                    )
                )
                .scalars()
                .all()
            )
            assert len(events) == 1
            assert "legacy untagged" not in str(events[0].resource)


async def test_a_note_from_a_blocked_system_is_hidden_until_it_is_open_again(
    app_session: AppSessionFactory,
) -> None:
    """Every route that answers with the note keeps its text back and says why. It is the
    person's note still: they may throw it away."""
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_headers(tenant))
        me = await _member_id(app_session, tenant, "op")
        ids: dict[str, uuid.UUID] = {}
        async with app_session(tenant) as db:
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=assistant.id)
            config = {"_plugin_name": "zz_unknown", "_connection_key": "primary"}
            conn = m.McpConnection(
                tenant_id=tenant, name="zz_unknown", server_url="", config=config
            )
            named = {"slug": f"t{tenant.hex[:10]}", "name": "T", "tier": "standard"}
            organization = m.Organization(id=tenant, region="eu", settings={}, **named)
            db.add_all([store, conn, organization])
            await db.flush()
            closed, team = f"zz_unknown/primary:member:{me}", "zz_unknown/primary:all"
            notes: tuple[tuple[str, list[str], dict[str, Any]], ...] = (
                ("noted", [closed], {}),
                ("proposed", [closed], {"status": "pending", "origin": "learned"}),
                ("proposed too", [closed], {"status": "pending", "origin": "learned"}),
                ("archived", [closed], {"archived_at": dt.datetime.now(dt.UTC)}),
                ("of the team", [team], {}),
                ("plain", [], {}),
            )
            for name, areas, kind in notes:
                note = m.MemoryRecord(
                    tenant_id=tenant,
                    store_id=store.id,
                    content=f"It is {name}",
                    record_metadata={"member_id": str(me), "data_areas": areas},
                    written_by=assistant.id,
                    **kind,
                )
                db.add(note)
                await db.flush()
                ids[name] = note.id

        async def _notes() -> dict[str, tuple[str, str, str | None]]:
            listed = await c.get("/api/v1/copilot/notes", headers=_headers(tenant))
            assert listed.status_code == 200, listed.text
            found = {n["id"]: (n["title"], n["content"], n["hidden"]) for n in listed.json()}
            return {name: found[str(one)] for name, one in ids.items() if str(one) in found}

        async def _blocked(*systems: str) -> None:
            async with app_session(tenant) as db:
                await change_settings(db, tenant, {"blocked_systems": list(systems)})

        everything = {name: (f"It is {name}", f"It is {name}", None) for name in ids}
        assert await _notes() == everything
        await _blocked("zz_unknown")
        blocked = ("noted", "proposed", "proposed too", "archived")
        hidden = dict.fromkeys(blocked, ("", "", "blocked"))
        assert await _notes() == everything | hidden

        # Nobody accepts, rewords or brings back what they cannot read.
        for name, method, way, body in (
            ("noted", "PATCH", "", {"content": "It is 43"}),
            ("archived", "POST", "/restore", None),
            ("proposed", "POST", "/accept", None),
        ):
            url = f"/api/v1/copilot/notes/{ids[name]}{way}"
            refused = await c.request(method, url, headers=_headers(tenant), json=body)
            assert refused.status_code == 409, refused.text
            assert "It is" not in refused.text and "delete" in refused.text
            assert refused.json()["detail"]["code"] == "note_blocked"
        url = f"/api/v1/copilot/notes/{ids.pop('proposed too')}/reject"
        rejected = await c.post(url, headers=_headers(tenant))
        answer = rejected.json()
        assert (answer["title"], answer["content"], answer["hidden"]) == ("", "", "blocked")
        gone = await c.delete(
            f"/api/v1/copilot/notes/{ids.pop('archived')}", headers=_headers(tenant)
        )
        assert gone.status_code == 204, gone.text

        await _blocked()
        assert await _notes() == {name: everything[name] for name in ids}
