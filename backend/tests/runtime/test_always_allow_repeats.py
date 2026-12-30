"""An "Always allow" rule and a call that repeats, through the real executor and
engine: the rule answers the same call three times in one run, then the card is
the person's. Every answer is a new leg, so the count has to survive them."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.api.v1._serializers import approval_to_dto, reader_limits
from oc8.approvals import decide_approval
from oc8.chat.turn_context import turn_keys
from oc8.knowledge.connectors.base import ConnectorError
from oc8.modelrouter import ToolCall
from oc8.runtime.states import RunState
from tests.agent.test_engine_direct_access import _copilot, _patch
from tests.agent.test_engine_parallel_reads import _RecordingServer, _ScriptedStream, _turn
from tests.approvals.test_tool_allow_rules import _anna
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import DirectOffice, chat_run, direct_office, grant
from tests.runtime.test_always_allow_chain import _execute

pytestmark = pytest.mark.asyncio

URL = "https://down.example/a"
TURN = "Bitte erledigen."
PARKED, DONE, QUEUED = (
    RunState.WAITING_FOR_APPROVAL.value,
    RunState.DONE.value,
    RunState.QUEUED.value,
)


class _Chat:
    """Anna's chat turn, with a model that calls one tool until told to stop."""

    def __init__(self, app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch) -> None:
        self.app_session, self.tenant = app_session, uuid.uuid4()
        self.server = _RecordingServer(delay_s=0)
        self.fetched: list[str] = []
        self.stop_after: int | None = None
        self.same = True
        self._ids = 0
        _patch(monkeypatch, self.server, [])

        async def down(url: str, **_kw: Any) -> tuple[str, str]:
            self.fetched.append(url)
            raise ConnectorError("HTTP 503")

        monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", down)

        def stream(*args: Any, **kw: Any) -> Any:
            return _ScriptedStream([self._turn()])(*args, **kw)

        monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)

    @property
    def ran(self) -> int:
        return len(self.fetched) + len(self.server.calls)

    def _turn(self) -> Any:
        if self.stop_after is not None and self.ran >= self.stop_after:
            return _turn("Done.")
        self._ids += 1
        arguments = {"url": URL} if self.page else {"id": 7 if self.same else self.ran}
        name = "fetch_url" if self.page else "update_record"
        return _turn("", ToolCall(id=f"c{self._ids}", name=name, arguments=arguments))

    async def open(self, *, page: bool) -> None:
        """A page: her personal agent. A connection's tool: Oscar."""
        self.page = page
        async with self.app_session(self.tenant) as db:
            self.office: DirectOffice = await direct_office(db, self.tenant)
            await grant(db, self.office)
            await _copilot(db, self.office)
            if page:
                agent = await db.get_one(m.Agent, self.office.copilot_id)
                agent.is_tenant_assistant = False
                agent.owner_member_id = self.office.member_id
                agent.guardrails = {"schema_version": 1, "basic": "vorsichtig", "rules": []}
                team = await db.get_one(m.Department, agent.department_id)
                team.frame = {**team.frame, "closed": True}
                team.kind, team.owner_member_id = "personal", self.office.member_id
            db.add(
                m.ToolAllowRule(
                    tenant_id=self.tenant,
                    member_id=self.office.member_id,
                    agent_id=self.office.copilot_id,
                    connection_id=None if page else self.office.connection_id,
                    tool_key="fetch_url" if page else "update_record",
                    scope="down.example" if page else None,
                )
            )
            await db.commit()
        await self.turn()

    async def turn(self) -> None:
        async with self.app_session(self.tenant) as db:
            message = m.ChatMessage(
                tenant_id=self.tenant,
                session_id=self.office.session_id,
                role="user",
                content=TURN,
            )
            db.add(message)
            await db.flush()
            chat = await db.get_one(m.ChatSession, self.office.session_id)
            chat.current_leaf_id = message.id
            run = await chat_run(
                db,
                self.office,
                state=QUEUED,
                extra={
                    **turn_keys(
                        turn_role="user", message=TURN, turn_text=TURN, transcript_until=None
                    ),
                    "reply_to_message_id": str(message.id),
                    "operator_role": "member",
                    "acting_token_role": "member",
                },
            )
            self.run_id = run.id
            await db.commit()

    async def go(self, legs: int = 40) -> str:
        """Legs until the run no longer goes on by itself; its state then."""
        for _ in range(legs):
            await _execute(self.tenant, self.run_id)
            async with self.app_session(self.tenant) as db:
                state = (await db.get_one(m.AgentRun, self.run_id)).state
            if state != QUEUED:
                return state
        return QUEUED

    async def waiting(self) -> Any:
        """The one card waiting for her, as she is shown it."""
        async with self.app_session(self.tenant) as db:
            card = (
                await db.scalars(
                    select(m.ApprovalRequest).where(
                        m.ApprovalRequest.action_type == "tool_send",
                        m.ApprovalRequest.status == "pending",
                    )
                )
            ).one()
            anna = await _anna(db, self.office)
            return approval_to_dto(card, await reader_limits(db, [card], reader=anna))

    async def yes(self) -> None:
        card_id = uuid.UUID((await self.waiting()).id)
        async with self.app_session(self.tenant) as db:
            card = await db.get_one(m.ApprovalRequest, card_id)
            anna = await _anna(db, self.office)
            await decide_approval(db, card, decision="approve", tenant_id=self.tenant, actor=anna)
            await db.commit()


@pytest.fixture
def chat(app_session: AppSessionFactory, redis_url: str, monkeypatch: pytest.MonkeyPatch) -> _Chat:
    return _Chat(app_session, monkeypatch)


def _says_the_rule_stopped(card: Any) -> None:
    """A flag, which the page says in the reader's language."""
    assert card.rule_limit_reached is True
    assert "three times" not in card.detail


@pytest.mark.parametrize("page", [True, False], ids=["personal-page", "oscar-connection"])
async def test_a_failing_call_that_repeats_ends_at_the_persons_card(
    chat: _Chat, page: bool
) -> None:
    chat.server.failures.add("update_record")
    await chat.open(page=page)
    assert await chat.go() == PARKED
    assert chat.ran == 3
    _says_the_rule_stopped(await chat.waiting())
    # Her own yes runs it once more; the next one is hers again.
    await chat.yes()
    assert await chat.go() == PARKED
    assert chat.ran == 4
    _says_the_rule_stopped(await chat.waiting())


async def test_the_card_keeps_the_reason_the_page_translates(chat: _Chat) -> None:
    chat.server.failures.add("update_record")
    await chat.open(page=False)
    assert await chat.go() == PARKED
    reason = {"code": "guardrail_strict"}
    async with chat.app_session(chat.tenant) as db:
        card = await db.get_one(m.ApprovalRequest, uuid.UUID((await chat.waiting()).id))
        card.reason_context = reason
        await db.commit()
    shown = await chat.waiting()
    assert shown.reason_context == reason and shown.rule_limit_reached is True


async def test_her_yes_to_the_fourth_card_lets_the_run_end(chat: _Chat) -> None:
    chat.server.failures.add("update_record")
    await chat.open(page=False)
    chat.stop_after = 4
    assert await chat.go() == PARKED
    chat.server.failures.clear()
    await chat.yes()
    assert await chat.go() == DONE
    assert chat.ran == 4


async def test_thirty_different_calls_under_one_rule_all_run(chat: _Chat) -> None:
    await chat.open(page=False)
    chat.same, chat.stop_after = False, 30
    assert await chat.go() == DONE
    assert [arguments["id"] for _name, arguments in chat.server.calls] == list(range(30))


async def test_the_next_turn_counts_anew(chat: _Chat) -> None:
    chat.server.failures.add("update_record")
    await chat.open(page=False)
    chat.stop_after = 3
    assert await chat.go() == DONE
    await chat.turn()
    chat.stop_after = 6
    assert await chat.go() == DONE
    assert chat.ran == 6
