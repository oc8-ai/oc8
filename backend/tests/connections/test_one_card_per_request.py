"""A change that waits for the person's yes is not asked for a second time by the turn that
answers what they write meanwhile: two cards, both approved, would carry it out twice."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete

from oc8 import models as m
from oc8.approvals import decide_approval
from oc8.capas.discovery import invalidate_discovery_cache
from oc8.config import get_settings
from oc8.copilot.direct_access import ALREADY_WAITS
from oc8.modelrouter import ToolCall
from tests.agent.test_engine_direct_access import TOOLS, _copilot, _patch
from tests.agent.test_engine_parallel_reads import _RecordingServer, _ScriptedStream, _turn
from tests.conftest import AppSessionFactory
from tests.connections.own_login import KEY, bridges, login, own_office, ship
from tests.connections.test_own_login_rule import _cards, _go, _made, _turn_of, _yes
from tests.copilot.direct_access_helpers import chat_run, direct_office, grant
from tests.copilot.test_direct_access_department_stage import _approver

pytestmark = pytest.mark.asyncio

DOORS = ["web", "messenger"]


@pytest.fixture(autouse=True)
def _capa(
    _connection_settings: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    ship(tmp_path, monkeypatch)
    yield
    get_settings.cache_clear()
    invalidate_discovery_cache()


def _change(tool: str = "update_record", **more: Any) -> ToolCall:
    return ToolCall(
        id=uuid.uuid4().hex, name=tool, arguments={"values": {"comment": "Monday"}, "id": 7, **more}
    )


def _reordered(tool: str = "update_record") -> ToolCall:
    return ToolCall(
        id=uuid.uuid4().hex, name=tool, arguments={"id": 7, "values": {"comment": "Monday"}}
    )


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("tool", ["update_record", "create_record"])
async def test_a_change_that_waits_is_not_asked_for_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, door: str, tool: str
) -> None:
    monkeypatch.setattr("tests.connections.own_login.TOOLS", [*TOOLS, "create_record"])
    recorder = _RecordingServer(delay_s=0)
    bridges(
        monkeypatch,
        recorder,
        [
            _turn("", _change(tool)),
            # What was written meanwhile: the change once more, then the answer.
            _turn("", _reordered(tool)),
            _turn("It is nine. Your change waits for you on the card."),
            # Another change asks, as ever.
            _turn("", _change(tool, id=8)),
            # The first one made, and wanted once more after it.
            _turn("", _change(tool)),
            _turn("Done."),
            _turn("", _change(tool)),
        ],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        first = await _turn_of(db, office, door)
        assert (await _go(db, office, agent, first)).status == "waiting_for_approval"
        (card,) = await _cards(db)

        # By the other door too: it is one conversation.
        between = await _turn_of(db, office, "messenger" if door == "web" else "web")
        result = await _go(db, office, agent, between)
        assert result.status == "done" and result.output.startswith("It is nine.")
        (call,) = result.tool_calls
        assert call["state"] == "denied" and ALREADY_WAITS in call["result"]
        assert [c.id for c in await _cards(db)] == [card.id]
        assert card.status == "pending" and _made(recorder) == []

        other = await _turn_of(db, office, door)
        assert (await _go(db, office, agent, other)).status == "waiting_for_approval"
        assert len(await _cards(db)) == 2

        assert (await _yes(db, office, card)).resumed_run_id == first.id
        await db.refresh(first)
        assert (await _go(db, office, agent, first, resumed=True)).status == "done"
        assert _made(recorder) == [tool]
        anew = await _turn_of(db, office, door)
        assert (await _go(db, office, agent, anew)).status == "waiting_for_approval"
        assert len(await _cards(db)) == 3 and _made(recorder) == [tool]


async def test_a_department_login_asks_once_through_both_stages(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _RecordingServer(delay_s=0)
    script = [_turn("", _change()), _turn("", _change()), _turn("Waits.")]
    script += [_turn("", _change()), _turn("Still waits."), _turn("", _change())]
    _patch(monkeypatch, recorder, script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(
            db,
            tenant,
            policy={"enabled": True, "read": True, "modify": True, "approval_actions": ["modify"]},
        )
        await grant(db, office)
        agent = await _copilot(db, office)
        assert (
            await _go(db, office, agent, await chat_run(db, office))
        ).status == "waiting_for_approval"
        (card,) = await _cards(db)
        assert (await _go(db, office, agent, await chat_run(db, office))).status == "done"
        assert len(await _cards(db)) == 1
        # Approved by the person, it waits for the department: still the same request.
        await _yes(db, office, card)
        assert (await _go(db, office, agent, await chat_run(db, office))).status == "done"
        (stage,) = [c for c in await _cards(db) if c.id != card.id]
        await decide_approval(
            db, stage, decision="reject", tenant_id=tenant, actor=await _approver(db, office)
        )
        assert (
            await _go(db, office, agent, await chat_run(db, office))
        ).status == "waiting_for_approval"


@pytest.mark.parametrize("what", ["conversation", "login", "ended", "expired", "person"])
async def test_a_card_that_is_not_for_this_or_leads_to_nothing_stops_nobody(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    """The yes to the open card would not be one to this call, or lead to nothing."""
    bridges(monkeypatch, _RecordingServer(delay_s=0), [_turn("", _change()), _turn("", _change())])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        first = await _turn_of(db, office, "web")
        assert (await _go(db, office, agent, first)).status == "waiting_for_approval"
        extra: dict[str, Any] = {}
        if what == "conversation":
            session = m.ChatSession(
                tenant_id=tenant, agent_id=office.copilot_id, member_id=office.member_id
            )
            db.add(session)
            await db.flush()
            extra["chat_session_id"] = str(session.id)
        elif what == "login":
            await db.execute(delete(m.Credential).where(m.Credential.tenant_id == tenant))
            await login(db, tenant, office.member_id, url="https://other.test")
        elif what == "ended":
            first.state = "interrupted"
        else:
            (card,) = await _cards(db)
            if what == "expired":
                card.expires_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)
            else:
                of = {**card.payload["direct_access"], "member_id": str(uuid.uuid4())}
                card.payload = {**card.payload, "direct_access": of}
        await db.flush()
        second = await chat_run(db, office, extra=extra)
        assert (await _go(db, office, agent, second)).status == "waiting_for_approval"
        assert len(await _cards(db)) == 2


async def test_two_turns_at_the_same_moment_open_one_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridges(monkeypatch, _RecordingServer(delay_s=0), [])
    tenant = uuid.uuid4()
    runs: list[uuid.UUID] = []
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        await _copilot(db, office)
        for door in DOORS:
            runs.append((await _turn_of(db, office, door)).id)
        await db.commit()
    together = asyncio.Barrier(2)

    def stream(*args: Any, **kw: Any) -> Any:
        messages = kw["messages"]
        called = any(message.role == "tool" for message in messages)

        async def _gen() -> Any:
            if not called:
                await together.wait()
            turn = _turn("It waits.") if called else _turn("", _change())
            async for chunk in _ScriptedStream([turn])(*args, **kw):
                yield chunk

        return _gen()

    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)

    async def worker(run_id: uuid.UUID) -> str:
        async with app_session(tenant) as db:
            agent = await db.get_one(m.Agent, office.copilot_id)
            run = await db.get_one(m.AgentRun, run_id)
            return str((await _go(db, office, agent, run)).status)

    ended = await asyncio.wait_for(asyncio.gather(*(worker(run_id) for run_id in runs)), 60)
    assert sorted(ended) == ["done", "waiting_for_approval"]
    async with app_session(tenant) as db:
        assert len(await _cards(db)) == 1


async def test_an_answered_question_asks_no_second_time(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A system's own question, answered: the call that goes on is held like any other."""
    recorder = _RecordingServer(delay_s=0)
    bridges(monkeypatch, recorder, [_turn("", _change(value="ACME")), _turn("It waits.")])
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        assert (
            await _go(db, office, agent, await _turn_of(db, office, "web"))
        ).status == "waiting_for_approval"
        (card,) = await _cards(db)
        asked = await chat_run(
            db,
            office,
            extra={
                "pending_elicitation": {
                    "connection": KEY,
                    "tool": "update_record",
                    "arguments": card.payload["arguments"],
                    "question": "Which customer?",
                    "merged": True,
                },
                "clarifications": [{"question": "Which customer?", "answer": "ACME"}],
            },
        )
        assert (await _go(db, office, agent, asked)).status == "done"
        assert len(await _cards(db)) == 1 and _made(recorder) == []


@pytest.mark.parametrize(
    ("again", "waits"),
    [
        ({"id": "7", "values": {"comment": " <p>Monday</p>"}}, True),
        # "And delete the phone number": the open card does not say so.
        ({"id": 7, "values": {"comment": "Monday", "phone": None}}, False),
        ({"id": 7, "values": {"comment": "Monday!"}}, False),
        ({"id": 7, "values": {"comment": "Tuesday"}}, False),
        ({"id": 70, "values": {"comment": "Monday"}}, False),
    ],
)
async def test_the_same_change_in_another_form_is_not_asked_for_again(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    again: dict[str, Any],
    waits: bool,
) -> None:
    recorder = _RecordingServer(delay_s=0)
    second = ToolCall(id="w2", name="update_record", arguments=again)
    script = [_turn("", _change()), _turn("", second), _turn("It waits.")]
    bridges(monkeypatch, recorder, script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await own_office(db, tenant)
        agent = await _copilot(db, office)
        await _go(db, office, agent, await _turn_of(db, office))
        result = await _go(db, office, agent, await _turn_of(db, office, "messenger"))
        assert result.status == ("done" if waits else "waiting_for_approval")
        first, *more = await _cards(db)
        assert first.payload["arguments"] == _change().arguments
        assert [card.payload["arguments"] for card in more] == ([] if waits else [again])
