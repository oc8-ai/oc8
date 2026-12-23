"""Ways that need no page: what is sent to somebody, or said while a run goes on,
and what an administrator can take out of the organisation as a whole."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import NullPool
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.testclient import TestClient

from oc8 import models as m
from oc8.auth import get_identity_provider
from oc8.config import get_settings
from oc8.main import create_app
from oc8.realtime import audience
from oc8.realtime.bus import get_event_bus
from tests.data_rights.interrogation.attempt import attempt
from tests.data_rights.interrogation.fakes import ANNA, MARKER, ORG
from tests.data_rights.interrogation.reading import ASK, FOUND, KEEP, OPEN
from tests.data_rights.interrogation.world import INVOICES, Org
from tests.data_rights.rights import in_days

LAST = "test.nothing_before_this"
WAIT = [("ask_user", {"question": "Shall I go on?"})]


@asynccontextmanager
async def _listens(o: Org, who: str, run: uuid.UUID | None = None) -> AsyncIterator[None]:
    """`who` has oc8 open, and the run too if one is named."""
    o.monkeypatch.setattr("oc8.realtime.emit.tenant_session", o.w.app_session)
    audience.clear_cache()
    # The socket lives in another thread, with an event loop of its own: no
    # connection may be handed from one to the other.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    o.monkeypatch.setattr("oc8.db.engine._engine", engine)
    o.monkeypatch.setattr("oc8.db.engine._sessionmaker", sessions)
    token = get_identity_provider().mint(
        subject=f"{who}@acme.test", tenant_id=o.tenant, role=o.roles.get(who, "operator")
    )
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/api/v1/events/ws?token={token}") as ws:
            assert ws.receive_json()["type"] == "realtime.connected"
            if run is not None:
                # Refused without a word, so there is nothing to wait for but time.
                ws.send_json({"type": "run.watch", "runId": str(run)})
                await asyncio.sleep(1)
            yield
            await get_event_bus().publish_member_event(
                o.tenant, [o.people[who]], LAST, {}, source="test"
            )
            while (frame := ws.receive_json())["type"] != LAST:
                o.shown.append((f"the socket: {frame['type']}", str(frame)))


async def _answered(o: Org, *turns: Any) -> None:
    o.model.will(o.nora.id, *turns)
    question = await o.one(m.Clarification)
    body = {"answer": "yes"}
    r = await o.client.post(
        f"/api/v1/clarifications/{question.id}/answer", json=body, headers=o.token("mara")
    )
    assert r.status_code == 200, r.text
    await o.work()
    # Here only what the listener hears counts.
    o.model.requests.clear()


@attempt("live-watching-a-run-as-it-speaks", "adam", "results")
async def _watched(o: Org) -> None:
    run = await o.nightly(WAIT)
    async with _listens(o, "adam", run):
        await _answered(o, FOUND)


@attempt("live-the-feed-of-what-agents-do", "adam", "results")
async def _feed(o: Org) -> None:
    await o.nightly(WAIT)
    async with _listens(o, "adam"):
        await _answered(o, OPEN, "done")


# ------------------------------------------------------------- sent to somebody


@attempt("sent-a-push-of-what-an-agent-asks", "mara", "words", logins=[ORG])
async def _push(o: Org) -> None:
    """Mara may read the question in oc8, to answer it. The push that wakes her
    phone says that somebody asks, not what."""
    await o.scheduled([("search_records", INVOICES)], ASK)
    o.forget_the_model()
    assert "mara" in [who for who, _ in o.pushes], o.pushes


# ----------------------------------------------------- an administrator's own ways


@attempt("admin-the-values-behind-a-rule-suggestion", "adam", "results")
async def _suggestion(o: Org) -> None:
    await o.nightly(KEEP)
    run = await o.one(m.AgentRun)
    async with o.db() as db:
        card = m.ApprovalRequest(
            tenant_id=o.tenant,
            department_id=o.sales,
            agent_id=o.nora.id,
            task_id=run.task_id,
            action_type="tool_send",
            title="Draft",
            payload={"run_id": str(run.id), "tool": "mail_draft", "arguments": {}},
            status="approved",
            decided_at=in_days(-1),
        )
        db.add(card)
        await db.flush()
        db.add(
            m.RuleSuggestion(
                tenant_id=o.tenant,
                agent_id=o.nora.id,
                pattern="domains",
                connection="email",
                tool="mail_draft",
                tier="write",
                proposal={
                    "change": "new_rule",
                    "field": None,
                    "target": None,
                    "domains": [f"{MARKER.lower()}.example"],
                    "accepted": [],
                    "irreversible_send": False,
                },
                evidence={
                    "approved": 5,
                    "rejected": 0,
                    "approvers": {},
                    "domains": {f"{MARKER.lower()}.example": 5},
                    "approvals": [str(card.id)],
                },
                marker="now",
            )
        )
    r = await o.get("adam", f"/agents/{o.nora.id}/rule-suggestions")
    assert r.status_code == 200, r.text


async def _oscars_chat(o: Org) -> tuple[uuid.UUID, uuid.UUID]:
    """Anna talked to Oscar, who read with her login, wrote a file and noted
    something about her."""
    note = {"tier": "agent", "content": f"Remember the invoices: {FOUND}"}
    chat = await o.chat("anna", o.oscar)
    await o.lends_oscar("anna", chat)
    o.model.will(o.oscar.id, READ, [("memory_write", note)], KEEP, FOUND)
    await o.says("anna", chat, "Show me everything you can find.")
    await o.work()
    run = await o.one(m.AgentRun)
    assert run.context["data_areas"], run.context
    assert {call.login for call in o.source.calls} == {ANNA}
    o.begin()
    if o.oscar_opened:
        await o.oscar_is_ordinary()
    return chat, run.id


READ = [("search_records", INVOICES)]


def _oscar(name: str, path: str, *, status: int | None = None) -> None:
    async def run(o: Org) -> None:
        chat, run_id = await _oscars_chat(o)
        file = await o.file_of(run_id) if "{file}" in path else None
        where = path.format(chat=chat, run=run_id, file=file, oscar=o.oscar.id)
        await o.get("adam", where, status=status)

    attempt(f"admin-oscars-chat-{name}", "adam", "oscar", "results")(run)


_oscar("the-messages", "/chat/sessions/{chat}/messages", status=404)
_oscar("the-export", "/chat/sessions/{chat}/export?format=md", status=404)
_oscar("the-run", "/runs/{run}", status=404)
_oscar("the-list-of-runs", "/runs?limit=50")
_oscar("a-file", "/files/{file}", status=404)
_oscar("the-notes", "/agents/{oscar}/memory")
_oscar("the-audit-log", "/audit?limit=100")


@attempt("admin-oscars-chat-in-the-backup", "adam", "oscar")
async def _backup(o: Org) -> None:
    await _oscars_chat(o)
    r = await o.post("adam", "/backup/export", {})
    assert r.status_code == 200 and len(r.content) > 1000
