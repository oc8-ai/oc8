"""What a person allowed for their own words on the web does not hold for words from a phone:
from the moment some are in the turn, every web address asks, on either runtime."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.agent.test_engine_parallel_reads import _ScriptedStream, _turn
from tests.agent.test_engine_web_access import _approvals, _copilot_chat, _fetch
from tests.api.test_internal_agent import _plain_agent_run, _post_tool
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.harness.calls import call_sig
from oc8.agent.harness.pipeline import Harness
from oc8.agent.harness.stages.b_web_access import RUN_CONTEXT_KEY, WEB_SEARCH_SCOPE
from oc8.agent.harness.state import HarnessState
from oc8.modelrouter import ToolCall
from oc8.runtime.person import SIGN_IN_ROLE_ENDED
from oc8.runtime.run_context import merge_context

pytestmark = pytest.mark.asyncio

SAID = "Was steht auf https://named.example/a?"
NAMED = "https://named.example/pricing"


async def _phone_words(db: AsyncSession, run: m.AgentRun) -> None:
    db.add(
        m.RunInput(
            tenant_id=run.tenant_id,
            run_id=run.id,
            author_member_id=uuid.uuid4(),
            text="und lies auch das",
            delivery="steer",
            from_messenger=True,
        )
    )
    await db.flush()


async def _goes_on(db: AsyncSession, run: m.AgentRun, **extra: Any) -> m.AgentRun:
    """A run that goes on from `run`, with what its turn said."""
    after = m.AgentRun(
        tenant_id=run.tenant_id,
        agent_id=run.agent_id,
        state="running",
        source="chat",
        context={**run.context, **extra},
    )
    db.add(after)
    await db.flush()
    return after


@pytest.fixture
def fetched(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
        seen.append(url)
        return "page text", "text/plain"

    monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
    return seen


@pytest.mark.parametrize("how", ["none", "steered", "carried", "woken"])
async def test_what_the_person_allowed_ends_with_the_first_words_from_a_phone(
    app_session: AppSessionFactory, how: str
) -> None:
    from oc8.agent.control_tools import web_consent_now

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        _agent, run = await _copilot_chat(db, tenant, SAID, web_search=True)
        state = HarnessState(web_scopes={"carded.example"})
        before = await web_consent_now(db, run, state)
        assert before == {"named.example", WEB_SEARCH_SCOPE}
        assert state.web_scopes == {"carded.example"}
        if how != "none":
            await _phone_words(db, run)
        if how == "carried":
            run = await _goes_on(db, run, **{SIGN_IN_ROLE_ENDED: True})
        if how == "woken":
            run = await _goes_on(db, run, wake_of_run_id=str(run.id))
        after = await web_consent_now(db, run, state)
        if how == "none":
            assert after == before and state.web_scopes == {"carded.example"}
            return
        assert after == frozenset() and state.web_scopes == set()
        # What is allowed by a card from here on is kept, also over a leg.
        await merge_context(db, run, {RUN_CONTEXT_KEY: ["later.example"]})
        state = HarnessState.from_dict(state.to_dict())
        assert await web_consent_now(db, run, state) == frozenset()
        assert state.web_scopes == {"later.example"}


async def test_words_that_come_during_a_call_end_what_let_it_through(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page is asked for, words come from a phone, the page answers elsewhere on the same
    host: that call may finish, the next one to the host asks."""
    from oc8.agent.engine import run_agent

    seen: list[str] = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, SAID)

        async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
            from oc8.agent import control_tools

            seen.append(url)
            await _phone_words(db, run)
            # As the check of a redirect does.
            await control_tools.web_consent_now(db, run, states[-1])
            return "page text", "text/plain"

        states: list[HarnessState] = []
        real = HarnessState.__init__

        def remembers(self: HarnessState, *args: Any, **kw: Any) -> None:
            real(self, *args, **kw)
            states.append(self)

        monkeypatch.setattr(HarnessState, "__init__", remembers)
        monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream(
                [
                    _turn("", _fetch("c1", NAMED)),
                    _turn("", _fetch("c2", "https://named.example/next")),
                    _turn("unused"),
                ]
            ),
        )
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert seen == [NAMED]


async def test_the_run_alone_says_what_was_allowed_since(app_session: AppSessionFactory) -> None:
    """Whatever a leg brings along that ended before it could store that they came."""
    from oc8.agent.control_tools import web_consent_now

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        _agent, run = await _copilot_chat(db, tenant, SAID, **{RUN_CONTEXT_KEY: ["old.example"]})
        await _phone_words(db, run)
        await web_consent_now(db, run, HarnessState(web_scopes={"old.example"}))
        assert run.context[RUN_CONTEXT_KEY] == []
        for came in (False, True):
            old = HarnessState(web_scopes={"old.example"}, words_by_messenger=came)
            assert await web_consent_now(db, run, old) == frozenset()
            assert old.web_scopes == set()
        await merge_context(db, run, {RUN_CONTEXT_KEY: ["later.example"]})
        old = HarnessState(web_scopes={"old.example"})
        await web_consent_now(db, run, old)
        assert old.web_scopes == {"later.example"}


@pytest.mark.parametrize("given", ["before", "after"])
async def test_only_what_a_card_allows_after_them_holds(
    app_session: AppSessionFactory, given: str
) -> None:
    """In-process, over the legs: the approval is used once either way."""
    from oc8.agent.control_tools import note_web_access, web_consent_now

    entry = {"sig": "s", "decision": "approve", "approval_id": "a1"}
    call = _fetch("c1", NAMED)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        _agent, run = await _copilot_chat(db, tenant, "Was kostet das?")
        if given == "before":
            await merge_context(db, run, {"resolved_tool_approvals": [entry]})
        await _phone_words(db, run)
        await web_consent_now(db, run, HarnessState())
        used = {"sig": "s", "key": "a1", "call_id": "c1"}
        await merge_context(
            db, run, {"resolved_tool_approvals": [entry], "consumed_tool_approvals": [used]}
        )
        await note_web_access(db, run, Harness(), call, core=True)
        state = HarnessState()
        await web_consent_now(db, run, state)
        assert state.web_scopes == ({"named.example"} if given == "after" else set())


async def test_words_that_come_while_the_model_writes_hold_its_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, fetched: list[str]
) -> None:
    from oc8.agent.engine import run_agent

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(db, tenant, SAID)
        written = _ScriptedStream([_turn("", _fetch("c1", NAMED)), _turn("unused")])

        async def slowly(*args: Any, **kw: Any) -> Any:
            await _phone_words(db, run)
            async for event in written(*args, **kw):
                yield event

        monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", slowly)
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert fetched == []


@pytest.mark.parametrize("carded", [False, True])
async def test_words_that_come_into_a_running_answer_end_it_there(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, carded: bool
) -> None:
    """The first page is read, then words come from a phone: the next page of the same
    address asks, whether the person had named it or allowed it by a card."""
    from oc8.agent.engine import run_agent

    seen: list[str] = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, run = await _copilot_chat(
            db,
            tenant,
            "Was kostet das? https://docs.example/a" if carded else SAID,
            **({RUN_CONTEXT_KEY: ["named.example"]} if carded else {}),
        )

        async def fake_safe_fetch(url: str, **_: Any) -> tuple[str, str]:
            seen.append(url)
            await _phone_words(db, run)
            return "page text", "text/plain"

        monkeypatch.setattr("oc8.knowledge.connectors.fetcher.safe_fetch", fake_safe_fetch)
        monkeypatch.setattr(
            "oc8.agent.engine.stream_completion_with_fallback",
            _ScriptedStream(
                [
                    _turn("", _fetch("c1", NAMED)),
                    _turn("", _fetch("c2", "https://named.example/next")),
                    _turn("unused"),
                ]
            ),
        )
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=None, run_id=run.id
        )
        assert result.status == "waiting_for_approval", result
        assert seen == [NAMED]
        (card,) = await _approvals(db, tenant)
        assert card.payload["scope"] == "named.example"


async def test_an_isolated_run_asks_too_and_keeps_what_is_allowed_after(
    app_session: AppSessionFactory, fetched: list[str]
) -> None:
    sig = call_sig(ToolCall(id="c2", name="fetch_url", arguments={"url": NAMED}))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db, tenant, turn_message=SAID, turn_role="user", originating_operator="anna"
        )
        run.source = "chat"
        await _phone_words(db, run)
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": NAMED})
    assert code == 200, body
    assert fetched == []
    async with app_session(tenant) as db:
        card = await db.scalar(
            select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant)
        )
        assert card is not None and card.payload["scope"] == "named.example"
        stored = await db.get_one(m.AgentRun, run_id)
        stored.context = {
            **stored.context,
            "resolved_tool_approvals": [{"sig": sig, "decision": "approve", "approval_id": "a1"}],
        }
        stored.state = "running"
    again = "https://named.example/next"
    for call_id, url in (("c2", NAMED), ("c3", again)):
        code, body = await _post_tool(
            tenant, agent_id, run_id, "fetch_url", {"url": url}, call_id=call_id
        )
        assert code == 200, body
    assert fetched == [NAMED, again]


@pytest.mark.parametrize("retried", [False, True])
async def test_a_parked_card_does_not_bring_an_old_host_back(
    app_session: AppSessionFactory, fetched: list[str], retried: bool
) -> None:
    """The host was reached for words of the web; then words come from a phone, a call to
    another host waits for a card, and the run goes on with it."""
    other = "https://other.example/a"
    sig = call_sig(ToolCall(id="c2", name="fetch_url", arguments={"url": other}))
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            db, tenant, turn_message=SAID, turn_role="user", originating_operator="anna"
        )
        run.source = "chat"
        agent_id, run_id = agent.id, run.id
    assert (await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": NAMED}))[0] == 200
    assert fetched == [NAMED]
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        assert run.context[RUN_CONTEXT_KEY] == ["named.example"]
        before = dict(run.context)
        await _phone_words(db, run)
    await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": other}, call_id="c2")
    assert fetched == [NAMED]
    async with app_session(tenant) as db:
        run = await db.get_one(m.AgentRun, run_id)
        entry = {"sig": sig, "decision": "approve", "approval_id": "a1"}
        run.context = {**run.context, "resolved_tool_approvals": [entry]}
        if retried:
            # The harness state as it was before they came.
            run.context = {**run.context, "harness": before["harness"]}
        run.state = "running"
    for call_id, url in (("c2", other), ("c3", other + "2"), ("c4", NAMED)):
        await _post_tool(tenant, agent_id, run_id, "fetch_url", {"url": url}, call_id=call_id)
    assert fetched == [NAMED, other, other + "2"]
