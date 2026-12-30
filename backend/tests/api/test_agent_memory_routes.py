"""What an agent noted and learned, for whoever may edit the agent.

`GET /agents/{id}/memory` lists the agent's notes with where each came from
(origin, reason, source run, archived); `PATCH` edits one (re-embedded,
never on a cloud model for a local-only note), `restore` brings an archived
lesson back, `accept`/`reject` decide a proposed (control) lesson, and
`PUT /agents/{id}/learning` is the agent's "Aus Ergebnissen lernen" switch.
Only an agent-writer reaches any of it -- everybody else gets the same 404
as a missing agent; a personal agent's memory is its owner's alone; the
Copilot's member notes go only through `/copilot/notes`, to their member.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.assistant import get_or_create_assistant
from oc8.learning.calls import LEARNING_TENANT_SETTING
from oc8.learning.reconcile import person_edited
from oc8.main import create_app
from tests.api.test_copilot_member import _client, _member_id
from tests.api.test_copilot_member import _headers as _copilot_headers
from tests.api.test_personal_agent_content import _headers, _http
from tests.api.test_personal_agent_content import _world as _api_world
from tests.conftest import AppSessionFactory
from tests.learning.helpers import WordEmbedRouter

pytestmark = pytest.mark.asyncio


class _Embedder(WordEmbedRouter):
    """Records every embed call's keyword arguments."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def embed(self, text: str, model: str | None = None, **kwargs: object) -> list[float]:
        self.calls.append({"text": text, "model": model, **kwargs})
        return await super().embed(text, model)


@pytest.fixture
def embedder(monkeypatch: pytest.MonkeyPatch) -> _Embedder:
    router = _Embedder()
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: router)
    return router


def _admin(tenant: uuid.UUID) -> dict[str, str]:
    return _headers(tenant, "admin", "org_admin")


def _owner(tenant: uuid.UUID) -> dict[str, str]:
    return _headers(tenant, "owner", "member")


async def _note(
    app_session: AppSessionFactory,
    tenant: uuid.UUID,
    agent: uuid.UUID,
    *,
    content: str = "Quotes go out with net prices.",
    origin: str = "learned",
    status: str = "approved",
    metadata: dict[str, Any] | None = None,
    archived: bool = False,
    reason: str | None = "The quote showed gross prices.",
    source_run_id: uuid.UUID | None = None,
) -> uuid.UUID:
    import datetime as dt

    async with app_session(tenant) as db:
        store = await db.scalar(
            select(m.MemoryStore).where(
                m.MemoryStore.tier == "agent", m.MemoryStore.owner_id == agent
            )
        )
        if store is None:
            store = m.MemoryStore(tenant_id=tenant, tier="agent", owner_id=agent)
            db.add(store)
            await db.flush()
        record = m.MemoryRecord(
            tenant_id=tenant,
            store_id=store.id,
            content=content,
            written_by=agent,
            origin=origin,
            status=status,
            record_metadata=metadata or {},
            reason=reason if origin == "learned" else None,
            source_run_id=source_run_id,
            archived_at=dt.datetime.now(dt.UTC) if archived else None,
        )
        db.add(record)
        await db.flush()
        return record.id


async def _record(
    app_session: AppSessionFactory, tenant: uuid.UUID, rid: uuid.UUID
) -> m.MemoryRecord:
    async with app_session(tenant) as db:
        record = await db.get(m.MemoryRecord, rid)
        assert record is not None
        return record


async def _events(
    app_session: AppSessionFactory, tenant: uuid.UUID, action: str
) -> list[m.AuditEvent]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == action))).scalars()
        )


# ---- list ----


async def test_the_list_says_where_each_note_came_from(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    async with app_session(w.tenant) as db:
        config = m.ModelConfig(
            tenant_id=w.tenant, provider="zz_unknown", model="x", locality="cloud"
        )
        db.add(config)
        await db.flush()
        (await db.get_one(m.Agent, w.standard_agent)).model_config_id = config.id
    run_id = uuid.uuid4()
    lesson = await _note(app_session, w.tenant, w.standard_agent, source_run_id=run_id)
    noted = await _note(
        app_session,
        w.tenant,
        w.standard_agent,
        content="Bob likes tea",
        origin="agent",
        metadata={"local_only": True},
    )
    archived = await _note(app_session, w.tenant, w.standard_agent, content="Old", archived=True)
    proposal = await _note(
        app_session, w.tenant, w.standard_agent, content="Ask before paying", status="pending"
    )
    rejected = await _note(
        app_session, w.tenant, w.standard_agent, content="Never ask", status="rejected"
    )
    async with _http() as http:
        r = await http.get(f"/api/v1/agents/{w.standard_agent}/memory", headers=_admin(w.tenant))
    assert r.status_code == 200, r.text
    by_id = {row["id"]: row for row in r.json()["records"]}
    assert set(by_id) == {str(lesson), str(noted), str(archived), str(proposal)}
    assert str(rejected) not in by_id  # kept for the audit, not listed
    first = by_id[str(lesson)]
    assert first["origin"] == "learned"
    assert first["reason"] == "The quote showed gross prices."
    assert first["sourceRunId"] == str(run_id)
    assert first["archived"] is False and first["status"] == "approved"
    assert by_id[str(noted)]["origin"] == "agent" and by_id[str(noted)]["reason"] is None
    assert by_id[str(noted)]["localModelOnly"] is True and first["localModelOnly"] is False
    assert by_id[str(archived)]["archived"] is True
    assert by_id[str(proposal)]["status"] == "pending"


async def test_an_edited_note_still_says_that_it_is_for_a_local_model_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _Embedder())
    w = await _api_world(app_session)
    note = await _note(app_session, w.tenant, w.standard_agent, metadata={"local_only": True})
    said = []
    for locality in ("cloud", "local"):
        async with app_session(w.tenant) as db:
            config = m.ModelConfig(
                tenant_id=w.tenant, provider="zz_unknown", model="x", locality=locality
            )
            db.add(config)
            await db.flush()
            (await db.get_one(m.Agent, w.standard_agent)).model_config_id = config.id
        async with _http() as http:
            r = await http.patch(
                f"/api/v1/agents/{w.standard_agent}/memory/{note}",
                json={"content": f"Reworded, {locality}"},
                headers=_admin(w.tenant),
            )
        assert r.status_code == 200, r.text
        said.append(r.json()["localModelOnly"])
    assert said == [True, False]


async def test_an_agent_without_notes_lists_nothing(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    async with _http() as http:
        r = await http.get(f"/api/v1/agents/{w.standard_agent}/memory", headers=_admin(w.tenant))
    assert r.status_code == 200, r.text
    assert r.json() == {"records": []}


async def test_only_agent_writers_reach_an_agents_memory(
    app_session: AppSessionFactory, embedder: _Embedder
) -> None:
    """The personal agent's memory is its owner's; an admin gets 404. The
    shared agent's memory is not the personal owner's to see (no right to
    edit it): 404 too, for every memory route."""
    w = await _api_world(app_session)
    personal = await _note(
        app_session, w.tenant, w.personal_agent, archived=True, status="approved"
    )
    standard = await _note(app_session, w.tenant, w.standard_agent, status="pending")
    cases = [
        (w.personal_agent, personal, _admin(w.tenant)),
        (w.standard_agent, standard, _owner(w.tenant)),
    ]
    async with _http() as http:
        for agent, rid, headers in cases:
            base = f"/api/v1/agents/{agent}"
            for method, path, body in (
                ("GET", "/memory", None),
                ("PATCH", f"/memory/{rid}", {"content": "Changed"}),
                ("POST", f"/memory/{rid}/restore", None),
                ("POST", f"/memory/{rid}/accept", None),
                ("POST", f"/memory/{rid}/reject", None),
                ("DELETE", f"/memory/{rid}", None),
                ("PUT", "/learning", {"enabled": False}),
            ):
                r = await http.request(method, base + path, json=body, headers=headers)
                assert r.status_code == 404, (method, path, r.status_code, r.text)
        mine = await http.get(f"/api/v1/agents/{w.personal_agent}/memory", headers=_owner(w.tenant))
    assert mine.status_code == 200, mine.text
    assert [row["id"] for row in mine.json()["records"]] == [str(personal)]
    assert (await _record(app_session, w.tenant, personal)).archived_at is not None
    assert (await _record(app_session, w.tenant, standard)).status == "pending"


async def test_a_record_of_another_agent_is_not_found(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    async with app_session(w.tenant) as db:
        nora = await db.get(m.Agent, w.standard_agent)
        assert nora is not None
        other = m.Agent(tenant_id=w.tenant, department_id=nora.department_id, name="Otto")
        db.add(other)
        await db.flush()
        other_id = other.id
    foreign = await _note(app_session, w.tenant, other_id)
    await _note(app_session, w.tenant, w.standard_agent)
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{foreign}",
            json={"content": "x"},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 404, r.text


# ---- edit ----


async def test_editing_a_lesson_keeps_it_learned_marks_the_person_and_re_embeds(
    app_session: AppSessionFactory, embedder: _Embedder
) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent)
    new = "Quotes for business customers go out with net prices."
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": new},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 200, r.text
    assert r.json()["content"] == new and r.json()["origin"] == "learned"
    assert r.json()["edited"] is True
    record = await _record(app_session, w.tenant, rid)
    assert record.content == new and record.origin == "learned"
    assert person_edited(record)
    assert record.record_metadata.get("edited_at")
    assert [c["text"] for c in embedder.calls] == [new]
    assert list(record.embedding) == await WordEmbedRouter().embed(new)  # type: ignore[arg-type]
    [event] = await _events(app_session, w.tenant, "agent.memory.updated")
    assert event.resource["record_id"] == str(rid)


async def test_editing_an_agents_note_makes_it_manual(
    app_session: AppSessionFactory, embedder: _Embedder
) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, origin="agent")
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": "Bob prefers green tea."},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 200, r.text
    assert (await _record(app_session, w.tenant, rid)).origin == "manual"


async def test_editing_a_local_only_note_never_embeds_on_a_cloud_model(
    app_session: AppSessionFactory, embedder: _Embedder
) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, metadata={"local_only": True})
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": "Keep the restricted ledger local."},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 200, r.text
    [call] = embedder.calls
    assert call.get("require_local")  # the router refuses any cloud model
    record = await _record(app_session, w.tenant, rid)
    assert record.record_metadata.get("local_only") is True


async def test_an_edit_without_an_embedder_keeps_no_stale_embedding(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oc8.modelrouter.router import EmbeddingUnavailable

    class _NoEmbedder(WordEmbedRouter):
        async def embed(self, text: str, model: str | None = None, **_: object) -> list[float]:
            raise EmbeddingUnavailable("no embedder")

    w = await _api_world(app_session)
    async with app_session(w.tenant) as db:
        store = m.MemoryStore(tenant_id=w.tenant, tier="agent", owner_id=w.standard_agent)
        db.add(store)
        await db.flush()
        record = m.MemoryRecord(
            tenant_id=w.tenant, store_id=store.id, content="old", written_by=w.standard_agent,
            embedding=await WordEmbedRouter().embed("old"), origin="learned",
        )  # fmt: skip
        db.add(record)
        await db.flush()
        rid = record.id
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _NoEmbedder())
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": "new"},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 200, r.text
    assert (await _record(app_session, w.tenant, rid)).embedding is None


async def test_an_empty_edit_is_refused(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent)
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": "   "},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 422, r.text


# ---- restore ----


async def test_restoring_an_archived_lesson_archives_its_live_successor(
    app_session: AppSessionFactory,
) -> None:
    """A chain old -> mid -> live: restoring `old` leaves exactly one live
    version -- `old` -- and the live successor is archived (kept, restorable)."""
    w = await _api_world(app_session)
    old = await _note(app_session, w.tenant, w.standard_agent, content="v1", archived=True)
    mid = await _note(
        app_session, w.tenant, w.standard_agent, content="v2", archived=True,
        metadata={"previous_record_id": str(old)},
    )  # fmt: skip
    live = await _note(
        app_session, w.tenant, w.standard_agent, content="v3",
        metadata={"previous_record_id": str(mid)},
    )  # fmt: skip
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{old}/restore", headers=_admin(w.tenant)
        )
        assert r.status_code == 200, r.text
        assert r.json()["archived"] is False
        listed = await http.get(
            f"/api/v1/agents/{w.standard_agent}/memory", headers=_admin(w.tenant)
        )
    live_ids = {row["id"] for row in listed.json()["records"] if not row["archived"]}
    assert live_ids == {str(old)}
    restored = await _record(app_session, w.tenant, old)
    assert restored.archived_at is None
    # Restoring is a use: the nightly archive does not retire it at once.
    assert restored.last_used_at is not None
    assert (await _record(app_session, w.tenant, live)).archived_at is not None
    [event] = await _events(app_session, w.tenant, "agent.memory.restored")
    assert event.resource["archived_successor_ids"] == [str(live)]


async def test_only_an_archived_record_is_restored(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent)
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}/restore", headers=_admin(w.tenant)
        )
    assert r.status_code == 409, r.text


async def test_restoring_back_and_forth_keeps_one_live_version(
    app_session: AppSessionFactory,
) -> None:
    """A -> B: restore A (B archived), then restore B -- only B is live."""
    w = await _api_world(app_session)
    a = await _note(app_session, w.tenant, w.standard_agent, content="v1", archived=True)
    b = await _note(
        app_session, w.tenant, w.standard_agent, content="v2",
        metadata={"previous_record_id": str(a)},
    )  # fmt: skip
    base = f"/api/v1/agents/{w.standard_agent}/memory"
    async with _http() as http:
        first = await http.post(f"{base}/{a}/restore", headers=_admin(w.tenant))
        assert first.status_code == 200, first.text
        second = await http.post(f"{base}/{b}/restore", headers=_admin(w.tenant))
        assert second.status_code == 200, second.text
        listed = await http.get(base, headers=_admin(w.tenant))
    live = {row["id"] for row in listed.json()["records"] if not row["archived"]}
    assert live == {str(b)}


async def test_restoring_the_middle_of_a_chain_archives_both_ends(
    app_session: AppSessionFactory,
) -> None:
    w = await _api_world(app_session)
    a = await _note(app_session, w.tenant, w.standard_agent, content="v1")
    b = await _note(
        app_session, w.tenant, w.standard_agent, content="v2", archived=True,
        metadata={"previous_record_id": str(a)},
    )  # fmt: skip
    c = await _note(
        app_session, w.tenant, w.standard_agent, content="v3",
        metadata={"previous_record_id": str(b)},
    )  # fmt: skip
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{b}/restore", headers=_admin(w.tenant)
        )
    assert r.status_code == 200, r.text
    assert (await _record(app_session, w.tenant, a)).archived_at is not None
    assert (await _record(app_session, w.tenant, b)).archived_at is None
    assert (await _record(app_session, w.tenant, c)).archived_at is not None


async def test_a_lesson_is_edited_within_the_recall_limit(
    app_session: AppSessionFactory, embedder: _Embedder
) -> None:
    from oc8.learning.reflect import LESSON_MAX_CHARS

    w = await _api_world(app_session)
    lesson = await _note(app_session, w.tenant, w.standard_agent)
    noted = await _note(app_session, w.tenant, w.standard_agent, origin="agent")
    long = "word " * (LESSON_MAX_CHARS // 5 + 1)
    base = f"/api/v1/agents/{w.standard_agent}/memory"
    async with _http() as http:
        refused = await http.patch(
            f"{base}/{lesson}", json={"content": long}, headers=_admin(w.tenant)
        )
        assert refused.status_code == 422, refused.text
        ok = await http.patch(f"{base}/{noted}", json={"content": long}, headers=_admin(w.tenant))
        assert ok.status_code == 200, ok.text
    assert (await _record(app_session, w.tenant, lesson)).content != long.strip()


async def test_a_rejected_record_is_not_edited(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, status="rejected")
    async with _http() as http:
        r = await http.patch(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}",
            json={"content": "x"},
            headers=_admin(w.tenant),
        )
    assert r.status_code == 409, r.text


async def test_an_archived_proposal_is_not_accepted(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, status="pending", archived=True)
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}/accept", headers=_admin(w.tenant)
        )
    assert r.status_code == 409, r.text


# ---- proposals ----


async def test_accepting_a_proposal_approves_it(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, status="pending")
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}/accept", headers=_admin(w.tenant)
        )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    record = await _record(app_session, w.tenant, rid)
    assert record.status == "approved" and record.approved_by is not None
    assert record.origin == "learned"
    assert len(await _events(app_session, w.tenant, "agent.memory.accepted")) == 1


async def test_rejecting_a_proposal_keeps_it_for_the_audit(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    rid = await _note(app_session, w.tenant, w.standard_agent, status="pending")
    async with _http() as http:
        r = await http.post(
            f"/api/v1/agents/{w.standard_agent}/memory/{rid}/reject", headers=_admin(w.tenant)
        )
        assert r.status_code == 200, r.text
        listed = await http.get(
            f"/api/v1/agents/{w.standard_agent}/memory", headers=_admin(w.tenant)
        )
    assert listed.json()["records"] == []
    assert (await _record(app_session, w.tenant, rid)).status == "rejected"
    assert len(await _events(app_session, w.tenant, "agent.memory.rejected")) == 1


@pytest.mark.parametrize("action", ["accept", "reject"])
async def test_only_a_proposed_lesson_is_decided(
    app_session: AppSessionFactory, action: str
) -> None:
    w = await _api_world(app_session)
    approved = await _note(app_session, w.tenant, w.standard_agent)
    agents_note = await _note(
        app_session, w.tenant, w.standard_agent, origin="agent", status="pending"
    )
    async with _http() as http:
        for rid in (approved, agents_note):
            r = await http.post(
                f"/api/v1/agents/{w.standard_agent}/memory/{rid}/{action}",
                headers=_admin(w.tenant),
            )
            assert r.status_code == 409, r.text


# ---- switches ----


async def test_the_learning_switch_is_written_at_once_and_audited(
    app_session: AppSessionFactory,
) -> None:
    w = await _api_world(app_session)
    async with _http() as http:
        r = await http.put(
            f"/api/v1/agents/{w.standard_agent}/learning",
            json={"enabled": False},
            headers=_admin(w.tenant),
        )
        assert r.status_code == 200, r.text
        assert r.json()["learnFromOutcomes"] is False
        detail = await http.get(f"/api/v1/agents/{w.standard_agent}", headers=_admin(w.tenant))
    assert detail.json()["learnFromOutcomes"] is False
    async with app_session(w.tenant) as db:
        agent = await db.get(m.Agent, w.standard_agent)
        assert agent is not None and agent.learn_from_outcomes is False
    [event] = await _events(app_session, w.tenant, "agent.learning.updated")
    assert event.resource["before"] == {"learn_from_outcomes": True}
    assert event.resource["after"] == {"learn_from_outcomes": False}


async def test_the_tenant_learning_switch(app_session: AppSessionFactory) -> None:
    w = await _api_world(app_session)
    async with app_session(w.tenant) as db:
        db.add(m.Organization(id=w.tenant, slug=f"t-{w.tenant.hex[:12]}", name="T"))
    async with _http() as http:
        before = await http.get("/api/v1/settings/learning", headers=_admin(w.tenant))
        assert before.status_code == 200, before.text
        assert before.json() == {"enabled": True}
        put = await http.put(
            "/api/v1/settings/learning", json={"enabled": False}, headers=_admin(w.tenant)
        )
        assert put.status_code == 200, put.text
        refused = await http.put(
            "/api/v1/settings/learning", json={"enabled": True}, headers=_owner(w.tenant)
        )
        assert refused.status_code == 403, refused.text
        after = await http.get("/api/v1/settings/learning", headers=_admin(w.tenant))
    assert after.json() == {"enabled": False}
    async with app_session(w.tenant) as db:
        org = await db.get(m.Organization, w.tenant)
        assert org is not None and org.settings[LEARNING_TENANT_SETTING] is False


# ---- the Copilot ----


async def test_copilot_member_notes_stay_with_their_member(app_session: AppSessionFactory) -> None:
    """An admin's generic memory routes never reach a member's Copilot note:
    not listed, not edited, accepted, rejected or restored. The member sees
    their own proposals on /copilot/notes and decides them there."""
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_copilot_headers(tenant, "op"))
        await c.get("/api/v1/copilot/profile", headers=_copilot_headers(tenant, "op2"))
        member_b = await _member_id(app_session, tenant, "op2")
        async with app_session(tenant) as db:
            assistant = await get_or_create_assistant(db, tenant_id=tenant)
            assistant_id = assistant.id
        meta = {"member_id": str(member_b)}
        proposal = await _note(app_session, tenant, assistant_id, status="pending", metadata=meta)
        accepted = await _note(app_session, tenant, assistant_id, status="pending", metadata=meta)
        archived = await _note(app_session, tenant, assistant_id, archived=True, metadata=meta)

        listed = await c.get(
            f"/api/v1/agents/{assistant_id}/memory", headers=_copilot_headers(tenant)
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["records"] == []
        for method, path in (
            ("PATCH", f"/memory/{proposal}"),
            ("POST", f"/memory/{proposal}/accept"),
            ("POST", f"/memory/{proposal}/reject"),
            ("POST", f"/memory/{archived}/restore"),
        ):
            r = await c.request(
                method,
                f"/api/v1/agents/{assistant_id}{path}",
                json={"content": "x"} if method == "PATCH" else None,
                headers=_copilot_headers(tenant),
            )
            assert r.status_code == 404, (method, path, r.text)

        # Another member cannot decide b's proposal either.
        foreign = await c.post(
            f"/api/v1/copilot/notes/{proposal}/accept", headers=_copilot_headers(tenant, "op")
        )
        assert foreign.status_code == 404, foreign.text

        mine = await c.get("/api/v1/copilot/notes", headers=_copilot_headers(tenant, "op2"))
        assert mine.status_code == 200, mine.text
        statuses = {n["id"]: (n["status"], n["origin"]) for n in mine.json()}
        assert statuses[str(proposal)] == ("pending", "learned")
        ok = await c.post(
            f"/api/v1/copilot/notes/{accepted}/accept", headers=_copilot_headers(tenant, "op2")
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["status"] == "approved"
        no = await c.post(
            f"/api/v1/copilot/notes/{proposal}/reject", headers=_copilot_headers(tenant, "op2")
        )
        assert no.status_code == 200, no.text
        again = await c.get("/api/v1/copilot/notes", headers=_copilot_headers(tenant, "op2"))
        assert str(proposal) not in {n["id"] for n in again.json()}
    assert (await _record(app_session, tenant, proposal)).status == "rejected"
    assert (await _record(app_session, tenant, accepted)).status == "approved"


async def test_a_member_restores_and_edits_only_their_own_copilot_notes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("oc8.memory.router.get_model_router", lambda: _Embedder())
    tenant = uuid.uuid4()
    app = create_app()
    async with LifespanManager(app), _client(app) as c:
        await c.get("/api/v1/copilot/profile", headers=_copilot_headers(tenant, "op"))
        await c.get("/api/v1/copilot/profile", headers=_copilot_headers(tenant, "op2"))
        member_b = await _member_id(app_session, tenant, "op2")
        async with app_session(tenant) as db:
            assistant_id = (await get_or_create_assistant(db, tenant_id=tenant)).id
        meta = {"member_id": str(member_b)}
        old = await _note(app_session, tenant, assistant_id, archived=True, metadata=meta)
        new = await _note(
            app_session, tenant, assistant_id, content="newer",
            metadata={**meta, "previous_record_id": str(old)},
        )  # fmt: skip

        listed = await c.get("/api/v1/copilot/notes", headers=_copilot_headers(tenant, "op2"))
        flags = {n["id"]: n["archived"] for n in listed.json()}
        assert flags == {str(old): True, str(new): False}

        for method, path in (("POST", f"{old}/restore"), ("PATCH", f"{new}")):
            foreign = await c.request(
                method,
                f"/api/v1/copilot/notes/{path}",
                json={"content": "x"} if method == "PATCH" else None,
                headers=_copilot_headers(tenant, "op"),
            )
            assert foreign.status_code == 404, foreign.text

        restored = await c.post(
            f"/api/v1/copilot/notes/{old}/restore", headers=_copilot_headers(tenant, "op2")
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["archived"] is False
        edited = await c.patch(
            f"/api/v1/copilot/notes/{old}",
            json={"content": "Send invoices on Mondays."},
            headers=_copilot_headers(tenant, "op2"),
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["content"] == "Send invoices on Mondays."
    assert (await _record(app_session, tenant, new)).archived_at is not None
    assert (await _record(app_session, tenant, old)).record_metadata.get("edited_by_member_id")
