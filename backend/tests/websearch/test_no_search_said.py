"""Oscar is told when he cannot search the web, how the person gets a search, and that his
follow-ups never can -- in the turn and in the closing answer without tools."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import SCHEDULE_FOLLOWUP
from oc8.agent.harness.wrap_up import wrap_up_messages
from oc8.websearch.service import save_tenant_setting
from tests.agents.test_chat_wrap_up import _run, _seed, _Stream
from tests.conftest import AppSessionFactory
from tests.websearch.conftest import FakeSearch
from tests.websearch.test_web_search_tool import _org

_OFF = "you cannot search the web in this turn"
_SWITCH = "with Web switched on"
_NONE = "this organisation has no web search"
_FOLLOWUP = "A follow-up cannot search the web"


def _text(messages: Any) -> str:
    return "\n".join(str(message.content) for message in messages)


async def _assistant_turn(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    context: dict[str, Any],
    *,
    provider: bool = True,
    assistant: bool = True,
) -> _Stream:
    """One turn that runs out of steps: its first request and its closing one."""
    tenant = uuid.uuid4()
    stream = _Stream()
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    agent_id, run_id = await _seed(app_session, tenant, context=context)
    async with app_session(tenant) as db:
        await _org(db, tenant)
        (await db.get_one(m.Agent, agent_id)).is_tenant_assistant = assistant
        if not provider:
            await save_tenant_setting(
                db, tenant_id=tenant, provider="off", base_url=None, api_key=None
            )
    await _run(app_session, tenant, agent_id, run_id)
    assert stream.calls[0]["tools"] and not stream.calls[-1]["tools"]
    return stream


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {},
        {"chat_channel": "zz", "chat_channel_external_id": "1"},
        {"followup": {"responsibility_id": None}},
    ],
    ids=["web", "messenger", "followup"],
)
async def test_a_turn_without_search_says_so_and_names_the_way(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    context: dict[str, Any],
) -> None:
    stream = await _assistant_turn(app_session, monkeypatch, context)
    assert "web_search" not in {tool.name for tool in stream.calls[0]["tools"]}
    closing = str(stream.calls[-1]["messages"][-1].content)
    closing = closing[closing.index("Stop working") :]
    for text in (_text(stream.calls[0]["messages"]), closing):
        assert _OFF in text and _SWITCH in text and _FOLLOWUP in text
        assert _NONE not in text


@pytest.mark.asyncio
async def test_without_any_search_nobody_is_sent_to_a_switch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_searxng: FakeSearch
) -> None:
    # Asked for on the message, and still not there.
    stream = await _assistant_turn(app_session, monkeypatch, {"web_search": True}, provider=False)
    for request in (stream.calls[0], stream.calls[-1]):
        text = _text(request["messages"])
        assert _NONE in text and _FOLLOWUP in text and _SWITCH not in text


@pytest.mark.asyncio
async def test_in_a_restricted_chat_nobody_is_sent_to_a_switch(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_searxng: FakeSearch
) -> None:
    """It would be refused there with Web switched on as well."""
    stream = await _assistant_turn(app_session, monkeypatch, {"contains_restricted": True})
    for request in (stream.calls[0], stream.calls[-1]):
        text = _text(request["messages"])
        assert "cannot search the web in this conversation" in text and _FOLLOWUP in text
        assert _SWITCH not in text and _NONE not in text


@pytest.mark.asyncio
async def test_a_turn_with_search_hears_only_of_the_follow_ups(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_searxng: FakeSearch
) -> None:
    stream = await _assistant_turn(app_session, monkeypatch, {"web_search": True})
    assert "web_search" in {tool.name for tool in stream.calls[0]["tools"]}
    for request in (stream.calls[0], stream.calls[-1]):
        text = _text(request["messages"])
        assert _FOLLOWUP in text and _OFF not in text and _NONE not in text


@pytest.mark.asyncio
async def test_another_agent_is_told_nothing_of_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_searxng: FakeSearch
) -> None:
    stream = await _assistant_turn(app_session, monkeypatch, {}, assistant=False)
    for request in (stream.calls[0], stream.calls[-1]):
        text = _text(request["messages"])
        assert _OFF not in text and _FOLLOWUP not in text


@pytest.mark.asyncio
async def test_the_isolated_runtime_closes_with_it_too(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, platform_searxng: FakeSearch
) -> None:
    """Its later steps do not build the instructions again: what they said is kept."""
    from tests.api.test_internal_agent import _plain_agent_run, _post_step

    stream = _Stream()
    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent.is_tenant_assistant = True
        agent.definition = {"max_steps": 1}
        run.source = "chat"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    for _ in range(3):
        await _post_step(tenant, agent_id, run_id)
        if not stream.calls[-1]["tools"]:
            break
    assert _OFF in _text(stream.calls[0]["messages"])
    closing = str(stream.calls[-1]["messages"][-1].content)
    assert not stream.calls[-1]["tools"]
    assert _OFF in closing[closing.index("Stop working") :]


def test_the_planning_tool_says_it() -> None:
    assert "cannot search the web" in SCHEDULE_FOLLOWUP.description


def test_the_closing_request_is_unchanged_without_facts() -> None:
    assert wrap_up_messages([]) == wrap_up_messages([], facts=None)
