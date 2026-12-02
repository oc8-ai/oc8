"""Web search as an agent's standing capability: every agent but the tenant
Assistant has it on each of its runs unless its own switch
(`definition["web_search"]`) is off -- with a provider for the tenant, and
never on a run that holds restricted material. The Assistant keeps the
person's per-message Web switch."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import (
    WEB_SEARCH_AGENT_OFF,
    WEB_SEARCH_LIMIT,
    WEB_SEARCH_NOT_REQUESTED,
    WEB_SEARCH_RESTRICTED,
)
from oc8.agent.harness.stages.b_web_access import WEB_SEARCH_SCOPE
from oc8.websearch.service import agent_switch, offered, save_tenant_setting
from tests.conftest import AppSessionFactory
from tests.websearch.conftest import FakeSearch
from tests.websearch.test_web_search_tool import _chat_run, _org, _search, _Stream

pytestmark = pytest.mark.asyncio


def _agent(*, assistant: bool = False, definition: dict[str, Any] | None = None) -> m.Agent:
    return m.Agent(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        name="A",
        definition=definition or {},
        presentation={},
        is_tenant_assistant=assistant,
    )


def _provider(monkeypatch: pytest.MonkeyPatch, fake: FakeSearch) -> None:
    from oc8.config import get_settings

    monkeypatch.setattr(get_settings(), "web_search_provider", "searxng")
    monkeypatch.setattr(get_settings(), "web_search_base_url", fake.base)


# ------------------------------------------------------------------ the rule


async def test_the_switch_is_on_unless_it_was_switched_off() -> None:
    assert agent_switch(None) is True
    assert agent_switch({}) is True
    assert agent_switch({"web_search": True}) is True
    assert agent_switch({"web_search": False}) is False
    # Only an explicit `false` is "off": anything unreadable keeps the default.
    assert agent_switch({"web_search": "no"}) is True


async def test_the_limit_is_worded_for_a_run_not_a_turn() -> None:
    # An agent's scheduled or triggered run has no "turn".
    assert "for this run" in WEB_SEARCH_LIMIT and "turn" not in WEB_SEARCH_LIMIT


async def test_an_agent_is_offered_it_on_any_run_with_a_provider(
    app_session: AppSessionFactory, fake: FakeSearch, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    agent = _agent()
    async with app_session(tenant) as db:
        await _org(db, tenant)

        async def is_offered(
            definition: dict[str, Any] | None,
            context: dict[str, Any] | None,
            *,
            restricted: bool = False,
        ) -> bool:
            return await offered(
                db,
                tenant_id=tenant,
                agent=agent,
                definition=definition,
                context=context,
                restricted=restricted,
            )

        # No provider anywhere: not offered.
        assert not await is_offered({}, {"task": "check the inbox"})
        _provider(monkeypatch, fake)
        # A schedule's, a trigger's or a delegated run's context sets nothing.
        assert await is_offered({}, {"task": "check the inbox"})
        assert await is_offered(None, None)
        # The agent's switch is off: the message's Web flag does not override it.
        assert not await is_offered({"web_search": False}, {"task": "go"})
        assert not await is_offered({"web_search": False}, {"web_search": True})
        # A run that holds restricted material never searches.
        assert not await is_offered({}, {"contains_restricted": True})
        assert not await is_offered({}, {}, restricted=True)
        # The tenant switched it off: that wins over the agent's switch.
        await save_tenant_setting(db, tenant_id=tenant, provider="off", base_url=None, api_key=None)
        assert not await is_offered({}, {"task": "go"})


async def test_the_assistant_keeps_the_per_message_switch(
    app_session: AppSessionFactory, fake: FakeSearch, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = uuid.uuid4()
    copilot = _agent(assistant=True)
    async with app_session(tenant) as db:
        await _org(db, tenant)
        _provider(monkeypatch, fake)

        async def is_offered(definition: dict[str, Any], context: dict[str, Any]) -> bool:
            return await offered(
                db, tenant_id=tenant, agent=copilot, definition=definition, context=context
            )

        assert not await is_offered({}, {"task": "go"})
        assert await is_offered({}, {"web_search": True})
        # No per-agent switch for it, in either direction.
        assert not await is_offered({"web_search": True}, {"task": "go"})
        assert await is_offered({"web_search": False}, {"web_search": True})


# ------------------------------------------------------------------ dispatch


async def test_an_agent_searches_without_the_message_flag(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        agent, task, run = await _chat_run(db, tenant, assistant=False)
        outcome = await _search(db, tenant, agent, task, run.id)
    assert "Hit 1" in outcome.output
    assert len(platform_searxng.seen) == 1


async def test_the_dispatch_refuses_an_agent_whose_switch_is_off(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        # The message's flag is on: the admin's switch still wins.
        agent, task, run = await _chat_run(db, tenant, assistant=False, web_search=True)
        agent.definition = {"web_search": False}
        await db.flush()
        outcome = await _search(db, tenant, agent, task, run.id)
    assert outcome.output == WEB_SEARCH_AGENT_OFF
    assert platform_searxng.seen == []


async def test_the_dispatch_reads_the_pinned_switch_not_the_draft(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    """A run executes its pinned version: switching the working copy off
    mid-run does not reach it, like every other behavioural field."""
    from oc8.agent.control_tools import execute_control_tool
    from oc8.authz.pdp import Decision, Effect
    from oc8.modelrouter import ToolCall

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        agent, task, run = await _chat_run(db, tenant, assistant=False)
        agent.definition = {"web_search": False}
        await db.flush()
        outcome = await execute_control_tool(
            db,
            tenant_id=tenant,
            agent=agent,
            task=task,
            tc=ToolCall(id="c1", name="web_search", arguments={"query": "oc8"}),
            decision=Decision(Effect.ALLOW),
            assigned_skills=[],
            active_skills=[],
            mcp_conn=None,
            originating_operator=None,
            run_id=run.id,
            pinned={"definition": {}, "narrowing": {}, "is_team_lead": False},
        )
    assert outcome is not None and "Hit 1" in outcome.output


async def test_the_dispatch_refuses_an_agents_restricted_run(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        agent, task, run = await _chat_run(db, tenant, assistant=False, contains_restricted=True)
        outcome = await _search(db, tenant, agent, task, run.id)
    assert outcome.output == WEB_SEARCH_RESTRICTED
    assert platform_searxng.seen == []


async def test_the_dispatch_still_refuses_the_assistant_without_the_flag(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        agent, task, run = await _chat_run(db, tenant)
        outcome = await _search(db, tenant, agent, task, run.id)
    assert outcome.output == WEB_SEARCH_NOT_REQUESTED
    assert platform_searxng.seen == []


# ------------------------------------------------------------------ in-process engine


async def _engine_tools(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str,
    context: dict[str, Any],
    definition: dict[str, Any] | None = None,
    assistant: bool = False,
    tenant_off: bool = False,
) -> set[str]:
    """The tool names the engine offers on the first step of one run."""
    from oc8.agent.engine import run_agent
    from tests.agent.test_engine_parallel_reads import (
        _fixture,
        _RecordingServer,
        _session_factory,
        _turn,
    )

    recorder = _RecordingServer(delay_s=0.0)
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _session_factory(recorder, ["read_a"]))
    script = _Stream([_turn("Nothing to do.")])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", script)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        if tenant_off:
            await _org(db, tenant)
            await save_tenant_setting(
                db, tenant_id=tenant, provider="off", base_url=None, api_key=None
            )
        agent, conn = await _fixture(
            db, tenant, tool_scopes={"read": ["read_a"]}, agent_definition=definition
        )
        agent.is_tenant_assistant = assistant
        run = m.AgentRun(
            tenant_id=tenant, agent_id=agent.id, state="running", source=source, context=context
        )
        db.add(run)
        await db.flush()
        await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run.id
        )
    assert script.tools
    return script.tools[0]


#: A run's source and the context it starts with: none of them carries the
#: message's Web flag. The delegated one carries its Copilot turn's snapshot
#: (`oc8.runtime.chat_turn`) of a turn WITHOUT Web.
_SOURCES: list[tuple[str, dict[str, Any]]] = [
    ("cron", {}),
    ("event", {"task": "a record changed"}),
    ("webhook", {"task": "an event arrived"}),
    ("manual", {"task": "go"}),
    ("chat", {"task": "go"}),
    ("delegation", {"task": "look it up", "chat_turn": {"url_fetches": 1}}),
]


@pytest.mark.parametrize(("source", "context"), _SOURCES)
async def test_the_engine_offers_it_to_an_agent_on_every_run_source(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    source: str,
    context: dict[str, Any],
) -> None:
    tools = await _engine_tools(app_session, monkeypatch, source=source, context=context)
    assert "web_search" in tools


@pytest.mark.parametrize(
    ("definition", "context", "tenant_off"),
    [
        # The agent's switch is off -- also against the message's own flag,
        # and on a sub-run delegated by a Copilot turn that had Web on.
        ({"web_search": False}, {}, False),
        ({"web_search": False}, {"web_search": True}, False),
        ({"web_search": False}, {"chat_turn": {"web_search": True}}, False),
        # The run starts restricted.
        ({}, {"contains_restricted": True}, False),
        # The organisation switched web search off.
        ({}, {}, True),
    ],
)
async def test_the_engine_withholds_it(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    definition: dict[str, Any],
    context: dict[str, Any],
    tenant_off: bool,
) -> None:
    tools = await _engine_tools(
        app_session,
        monkeypatch,
        source="chat",
        context=context,
        definition=definition,
        tenant_off=tenant_off,
    )
    assert "web_search" not in tools


async def test_the_engine_withholds_it_without_a_provider(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = await _engine_tools(app_session, monkeypatch, source="cron", context={})
    assert "web_search" not in tools


@pytest.mark.parametrize(("web", "offered_tool"), [(True, True), (False, False)])
async def test_the_engine_offers_the_assistant_only_what_the_message_asked(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    web: bool,
    offered_tool: bool,
) -> None:
    tools = await _engine_tools(
        app_session,
        monkeypatch,
        source="chat",
        context={"task": "go", **({"web_search": True} if web else {})},
        assistant=True,
    )
    assert ("web_search" in tools) is offered_tool


# ------------------------------------------------------------------ isolated runtime


async def _isolated_tools(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str = "cron",
    context: dict[str, Any] | None = None,
    definition: dict[str, Any] | None = None,
    assistant: bool = False,
    tenant_off: bool = False,
) -> set[str]:
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.api.test_internal_agent import _as_stream, _plain_agent_run, _post_step

    seen: dict[str, Any] = {}

    async def fake_complete(*_args: object, **kw: Any) -> CompletionResult:
        seen["tools"] = kw["tools"]
        return CompletionResult(
            text="ok",
            tool_calls=[],
            usage=Usage(tokens_in=1, tokens_out=1),
            stop_reason="stop",
            provider="ollama",
            model="m",
        )

    monkeypatch.setattr(
        "oc8.api.v1.internal_agent.stream_completion_with_fallback", _as_stream(fake_complete)
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        await _org(db, tenant)
        if tenant_off:
            await save_tenant_setting(
                db, tenant_id=tenant, provider="off", base_url=None, api_key=None
            )
        agent, _task, run = await _plain_agent_run(db, tenant, **(context or {}))
        agent.definition = definition or {}
        agent.is_tenant_assistant = assistant
        run.source = source
        await db.flush()
        agent_id, run_id = agent.id, run.id
    await _post_step(tenant, agent_id, run_id)
    return {t.name for t in seen["tools"]}


@pytest.mark.parametrize(("source", "context"), _SOURCES)
async def test_the_isolated_runtime_offers_it_to_an_agent_on_every_run_source(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    source: str,
    context: dict[str, Any],
) -> None:
    tools = await _isolated_tools(app_session, monkeypatch, source=source, context=context)
    assert "web_search" in tools


@pytest.mark.parametrize(
    ("definition", "context", "tenant_off"),
    [
        ({"web_search": False}, {}, False),
        ({"web_search": False}, {"web_search": True}, False),
        ({}, {"contains_restricted": True}, False),
        ({}, {}, True),
    ],
)
async def test_the_isolated_runtime_withholds_it(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
    definition: dict[str, Any],
    context: dict[str, Any],
    tenant_off: bool,
) -> None:
    tools = await _isolated_tools(
        app_session, monkeypatch, context=context, definition=definition, tenant_off=tenant_off
    )
    assert "web_search" not in tools


async def test_the_isolated_runtime_withholds_it_without_a_provider(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "web_search" not in await _isolated_tools(app_session, monkeypatch)


async def test_the_isolated_dispatch_refuses_an_agent_whose_switch_is_off(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    from tests.api.test_internal_agent import _plain_agent_run, _post_tool

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            # No person on this run: a search was approved earlier (b_web_access).
            db,
            tenant,
            harness={"web_scopes": [WEB_SEARCH_SCOPE]},
        )
        agent.definition = {"web_search": False}
        await db.flush()
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "web_search", {"query": "oc8"})
    assert code == 200, body
    assert body["output"].endswith(WEB_SEARCH_AGENT_OFF.removeprefix("ERROR: "))
    assert platform_searxng.seen == []


async def test_the_isolated_dispatch_runs_an_agents_search_without_the_flag(
    app_session: AppSessionFactory, platform_searxng: FakeSearch
) -> None:
    from tests.api.test_internal_agent import _plain_agent_run, _post_tool

    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(
            # No person on this run: a search was approved earlier (b_web_access).
            db,
            tenant,
            harness={"web_scopes": [WEB_SEARCH_SCOPE]},
        )
        agent_id, run_id = agent.id, run.id
    code, body = await _post_tool(tenant, agent_id, run_id, "web_search", {"query": "oc8"})
    assert code == 200, body
    assert "Hit 1" in body["output"]
