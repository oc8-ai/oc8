"""What a run read limits its live events too, over the real sockets: on top of
whose socket they reach anyway, never instead of it."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from oc8 import models as m
from oc8.agent.control_tools import REQUEST_DECISION
from oc8.agent.run_files import RunFiles, current_run_files
from oc8.approvals.service import publish_created, raise_approval
from oc8.auth import get_identity_provider
from oc8.authz.permissions import MEMBER_ROLE, ORG_ADMIN
from oc8.data_rights.touched import inherit_from_files
from oc8.db.engine import get_engine
from oc8.db.session import tenant_session
from oc8.main import create_app
from oc8.modelrouter import CompletionResult, Usage
from oc8.realtime import audience, emit
from oc8.realtime.bus import get_event_bus
from oc8.runtime.clarification import request_clarification
from tests.api.test_internal_agent import _as_stream
from tests.data_rights.test_touched import SECRET, Office, office

__all__ = ["office"]

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("redis_url")]

LAST = "test.nothing_before_this"


@pytest.fixture(autouse=True)
def _own_sessions(shipped_capas: None, office: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    """The application's connections belong to the socket's event loop."""
    monkeypatch.setattr(emit, "tenant_session", office.world.app_session)
    audience.clear_cache()


class Socket:
    def __init__(self, office: Office, ws: Any, member_id: uuid.UUID) -> None:
        self.office, self.ws, self.member_id = office, ws, member_id

    def watch(self, run_id: uuid.UUID) -> None:
        self.ws.send_json({"type": "run.watch", "runId": str(run_id)})

    async def received(self) -> list[Any]:
        """Everything it was sent up to now."""
        await get_event_bus().publish_member_event(
            self.office.world.tenant, [self.member_id], LAST, {}, source="test"
        )
        frames = []
        while (frame := self.ws.receive_json())["type"] != LAST:
            frames.append(frame)
        return frames


@contextmanager
def socket(
    office: Office, who: str, role: str = MEMBER_ROLE, *, watching: uuid.UUID | None = None
) -> Iterator[Socket]:
    token = get_identity_provider().mint(
        subject=f"{who}@acme.test", tenant_id=office.world.tenant, role=role
    )
    with TestClient(create_app()) as client:
        with client.websocket_connect(f"/api/v1/events/ws?token={token}") as ws:
            assert ws.receive_json() == {
                "type": "realtime.connected",
                "feed": role == ORG_ADMIN,
            }
            opened = Socket(office, ws, getattr(office, who))
            if watching is not None:
                opened.watch(watching)
                assert ws.receive_json() == {"type": "run.watching", "runId": str(watching)}
            yield opened


async def speaks(office: Office, run_id: uuid.UUID) -> None:
    """The run streams a word, and writes a line for the feed."""
    async with office.world.app_session(office.world.tenant) as db:
        emit.works_for_run(db, run_id)
        await emit.publish_run_token_delta(
            office.world.tenant, run_id=run_id, agent_id=office.agent.id, text=SECRET, db=db
        )
        await emit.record_activity(
            db,
            tenant_id=office.world.tenant,
            agent_id=office.agent.id,
            status="info",
            message=SECRET,
        )


async def prints(office: Office, run_id: uuid.UUID) -> None:
    """A container's output, published by the worker, which holds no session."""
    await emit.publish_run_output_delta(
        office.world.tenant, run_id=run_id, agent_id=office.agent.id, chunk=SECRET
    )


async def notes_elsewhere(office: Office, run_id: uuid.UUID, *entries: str) -> None:
    """Another process notes what the run read: nothing here hears of it."""
    async with office.world.app_session(office.world.tenant) as db:
        await db.execute(
            text(
                "UPDATE agent_run SET context = context || "
                "jsonb_build_object('data_areas', CAST(:entries AS text[])) WHERE id = :id"
            ),
            {"entries": list(entries), "id": run_id},
        )


async def test_the_areas_let_nobody_listen_who_may_not_watch(office: Office) -> None:
    """Cleo may see accounting, but not Anna's conversation with the agent."""
    run_id = await office.left(office.accounting, by=office.anna)
    with socket(office, "cleo") as cleo:
        cleo.watch(run_id)
        await speaks(office, run_id)
        assert await cleo.received() == []


async def test_who_watches_the_run_hears_it_and_no_feed_line(office: Office) -> None:
    run_id = await office.left(office.accounting, by=office.anna)
    with socket(office, "anna", watching=run_id) as anna:
        await speaks(office, run_id)
        [frame] = await anna.received()
        assert (frame["type"], frame["data"]["text"]) == ("run.token_delta", SECRET)
        assert not {"audience", "limit"} & set(frame)


async def test_who_watches_a_run_hears_nothing_the_areas_withhold(office: Office) -> None:
    run_id = await office.left(office.own(office.cleo), by=office.anna, data_areas_unasked=True)
    with socket(office, "anna", watching=run_id) as anna:
        await speaks(office, run_id)
        assert await anna.received() == []


@pytest.mark.parametrize(("who", "heard"), [("anna", 2), ("ben", 0)])
async def test_the_feed_follows_the_areas(office: Office, who: str, heard: int) -> None:
    run_id = await office.left(office.accounting)
    with socket(office, who, ORG_ADMIN) as feed:
        await speaks(office, run_id)
        assert len(await feed.received()) == heard


async def test_a_question_is_announced_without_its_words(office: Office) -> None:
    """The socket says that a run waits; the words come from the API."""
    run_id = await office.left(office.accounting)
    async with office.world.app_session(office.world.tenant) as db:
        (await db.get_one(m.AgentRun, run_id)).state = "running"
    with socket(office, "ben", ORG_ADMIN) as feed:
        async with office.world.app_session(office.world.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            await request_clarification(db, run=run, question=SECRET)
        frames = await feed.received()
        assert "waiting_for_input" in [f["data"].get("state") for f in frames]
        assert SECRET not in str(frames)


async def test_what_another_process_notes_limits_the_very_next_event(office: Office) -> None:
    run_id = await office.left()
    with socket(office, "ben", ORG_ADMIN) as ben:
        await prints(office, run_id)
        assert len(await ben.received()) == 1
        await notes_elsewhere(office, run_id, office.accounting)
        await prints(office, run_id)
        assert await ben.received() == []


async def test_an_answer_does_not_outlive_a_run_that_reads_more(office: Office) -> None:
    run_id = await office.left(office.accounting)
    with socket(office, "anna", ORG_ADMIN) as anna:
        await prints(office, run_id)
        assert len(await anna.received()) == 1
        await notes_elsewhere(office, run_id, office.accounting, f"{office.system}:sales")
        await prints(office, run_id)
        assert await anna.received() == []


async def test_a_file_from_a_schedule_leaves_a_persons_run_theirs(office: Office) -> None:
    """Ben reaches accounting only through the agent, which is released to his
    team; what a schedule read there was judged for him as he read its file."""
    await office.world.release_agent(office.agent, "odoo", {"accounting"}, office.team)
    office.run_id = await office.scheduled()
    await office.call("search_records", {"model": "account.move", "fields": ["name"]})
    file_run = office.run_id
    await office.file(file_run)
    asked = await office.asked_by(office.ben)
    assert SECRET in await office.tool(asked, "read_run_file", filename="report.txt")
    assert await office.areas(asked) == [office.accounting]
    body = (await office.get(f"/runs/{asked}", "ben@acme.test")).json()
    assert body["contentHidden"] is False
    with socket(office, "ben", watching=asked) as ben:
        await speaks(office, asked)
        assert len(await ben.received()) == 1


async def test_a_file_a_schedule_reads_was_read_for_nobody(office: Office) -> None:
    file_id = await office.file(await office.left(office.accounting, by=office.anna))
    reading = await office.scheduled()
    async with office.world.app_session(office.world.tenant) as db:
        await inherit_from_files(db, await db.get_one(m.AgentRun, reading), [file_id])
    async with office.world.app_session(office.world.tenant) as db:
        run = await db.get_one(m.AgentRun, reading)
        assert run.context["data_areas"] == [office.accounting]
        assert run.context["data_areas_unasked"] is True


# ------------------------------------------------------------------------ cards


@pytest.mark.parametrize("read", [True, False])
async def test_a_card_is_announced_without_what_its_run_read(office: Office, read: bool) -> None:
    run_id = await office.left(*([office.accounting] if read else []), by=office.anna)
    with socket(office, "ben", ORG_ADMIN) as ben:
        answer = await office.tool(
            run_id, REQUEST_DECISION.name, question=SECRET, context=f"{SECRET}, dun them?"
        )
        assert answer.startswith("Recorded"), answer
        frames = await ben.received()
        [card] = [frame for frame in frames if frame["type"] == "approval.created"]
        assert card["data"]["approval_id"] and card["data"]["agent_id"]
        assert (SECRET in str(card)) is not read


@pytest.mark.parametrize("read", [True, False])
async def test_a_flows_card_is_announced_without_what_its_stages_read(
    office: Office, read: bool
) -> None:
    run_id = await office.left(*([office.accounting] if read else []))
    w = office.world
    async with w.app_session(w.tenant) as db:
        flow = m.Flow(tenant_id=w.tenant, name="Dunning")
        db.add(flow)
        await db.flush()
        version = m.FlowVersion(
            tenant_id=w.tenant, flow_id=flow.id, semver="1", spec={}, artifact_hash=b"x"
        )
        db.add(version)
        await db.flush()
        flow_run = m.FlowRun(
            tenant_id=w.tenant,
            flow_version_id=version.id,
            status="running",
            context={"stages": {"look": {"run_id": str(run_id), "output": SECRET}}},
        )
        db.add(flow_run)
        await db.flush()
        flow_run_id = flow_run.id
    with socket(office, "ben", ORG_ADMIN) as ben:
        async with w.app_session(w.tenant) as db:
            card = await raise_approval(
                db,
                tenant_id=w.tenant,
                agent_id=None,
                action_type="flow_approval",
                title=f"Flow 'Dunning': {SECRET}",
                detail=SECRET,
                payload={"flow_run_id": str(flow_run_id), "stage_id": "ask"},
                department_id=office.team,
            )
            await publish_created(db, card)
        [frame] = [f for f in await ben.received() if f["type"] == "approval.created"]
        assert frame["data"]["approval_id"] == str(card.id)
        assert (SECRET in str(frame)) is not read


# ------------------------------------------------------- files of a leg still open


def _keeps_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    kept: dict[str, bytes] = {}

    async def put(key: str, raw: bytes, *_a: Any) -> None:
        kept[key] = raw

    async def stored(key: str) -> bytes:
        return kept[key]

    monkeypatch.setattr("oc8.storage.s3.put_object", put)
    monkeypatch.setattr("oc8.storage.s3.get_object", stored)


async def test_a_file_carries_what_its_run_had_read_before_the_leg_commits(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The in-process engine's leg is one transaction; a file a tool returns is
    stored in another, at once."""
    _keeps_bytes(monkeypatch)
    office.kind = "engine"
    office.run_id = await office.scheduled()
    seen: list[Any] = []

    async def returns_a_file(name: str, arguments: dict[str, Any]) -> str:
        files = current_run_files()
        assert files is not None
        said, file_id = await files.keep_file(
            name="acme-overdue.txt", content_type="text/plain", raw=SECRET.encode()
        )
        assert file_id is not None, said
        assert await office.areas(office.run_id) == []  # the leg's own, still
        asked = await office.asked_by(office.ben)
        seen.append(await office.get(f"/files/{file_id}", "ben@acme.test"))
        seen.append(await office.get(f"/files/{file_id}", "anna@acme.test"))
        path = f"/agents/{office.agent.id}/workspace/files"
        seen.append(await office.get(path, "ben@acme.test"))
        seen.append(await office.tool(asked, "read_run_file", filename="acme-overdue.txt"))
        async with office.world.app_session(office.world.tenant) as db:
            asking = RunFiles.of(await db.get_one(m.AgentRun, asked))
            seen.append(await asking.find_by_id(db, str(file_id)))
        reading = await office.asked_by(office.anna)
        assert SECRET in await office.tool(reading, "read_run_file", filename="acme-overdue.txt")
        seen.append(await office.areas(reading))
        return said

    office.bridge.call = returns_a_file  # type: ignore[method-assign]
    await office.call("search_records", {"model": "account.move", "fields": ["name"]})
    refused, allowed, listed, read, found, inherited = seen
    assert refused.status_code == 404
    assert (allowed.status_code, allowed.text) == (200, SECRET)
    assert "acme-overdue" not in listed.text
    assert read == "ERROR: no such file: acme-overdue.txt"
    assert found is None
    assert inherited == [office.accounting]


@pytest.mark.parametrize("kind", ["engine", "internal_agent"])
async def test_reads_sent_together_are_noted_before_any_returns_a_file(
    office: Office, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _keeps_bytes(monkeypatch)
    office.kind = kind
    office.run_id = await office.scheduled()
    opened: list[int] = []

    async def returns_a_file(name: str, arguments: dict[str, Any]) -> str:
        files = current_run_files()
        if files is None:
            async with office.world.app_session(office.world.tenant) as db:
                files = RunFiles.of(await db.get_one(m.AgentRun, office.run_id))
        said, file_id = await files.keep_file(
            name=f"{uuid.uuid4()}.txt", content_type="text/plain", raw=SECRET.encode()
        )
        opened.append((await office.get(f"/files/{file_id}", "ben@acme.test")).status_code)
        return said

    office.bridge.call = returns_a_file  # type: ignore[method-assign]
    read = {"model": "account.move", "fields": ["name"]}
    await office.calls([("search_records", {**read, "limit": n}) for n in (1, 2)])
    assert opened == [404, 404]


# ------------------------------------------------------- the session it borrows


@pytest.mark.parametrize("fails", ["personal_audience", "content_reach"])
async def test_a_failed_lookup_leaves_the_callers_work_alone(
    office: Office, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    run_id = await office.left(office.accounting)

    async def broken(db: Any, _key: uuid.UUID) -> Any:
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(audience, fails, broken)
    w = office.world
    with socket(office, "anna", ORG_ADMIN) as anna:
        async with w.app_session(w.tenant) as db:
            run = await db.get_one(m.AgentRun, run_id)
            run.context = {**run.context, "before": 1}
            await db.flush()
            await emit.publish_run_token_delta(
                w.tenant, run_id=run_id, agent_id=office.agent.id, text=SECRET, db=db
            )
            run.context = {**run.context, "after": 1}
        assert await anna.received() == []
    async with w.app_session(w.tenant) as db:
        context = (await db.get_one(m.AgentRun, run_id)).context
        assert (context["before"], context["after"]) == (1, 1)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many connections were in use each time a live event took one more."""
    counts: list[int] = []

    def counted(tenant_id: uuid.UUID) -> Any:
        counts.append(get_engine().sync_engine.pool.checkedout())  # type: ignore[attr-defined]
        return tenant_session(tenant_id)

    monkeypatch.setattr(emit, "tenant_session", counted)
    return counts


async def test_a_tool_request_holds_one_connection(office: Office, held: list[int]) -> None:
    office.kind = "internal_agent"
    await office.call("search_records", {"model": "account.move", "fields": ["name"]})
    assert await office.areas(office.run_id) == [office.accounting]
    assert held and set(held) == {0}


async def test_a_step_holds_one_connection(
    office: Office, held: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answers(*_a: Any, **_kw: Any) -> CompletionResult:
        return CompletionResult(
            text="Nothing overdue.",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="openai_compatible",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(answers)
    )
    [said] = await office._post(f"/api/v1/internal/agent/{office.run_id}/step", [{}])
    assert said["text"] == "Nothing overdue."
    assert held and set(held) == {0}


async def test_a_session_whose_binding_ended_is_not_joined_by_a_second(
    office: Office, held: list[int]
) -> None:
    """Something read on it after the commit: it holds a connection already."""
    run_id = await office.left(office.accounting)
    with socket(office, "anna", ORG_ADMIN) as anna:
        async with office.world.app_session(office.world.tenant) as db:
            await db.commit()
            await db.execute(text("SELECT 1"))
            await emit.publish_run_token_delta(
                office.world.tenant, run_id=run_id, agent_id=office.agent.id, text=SECRET, db=db
            )
        assert len(await anna.received()) == 1
    assert held == []
