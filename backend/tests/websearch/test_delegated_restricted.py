"""A delegated sub-run of a restricted run is restricted from its first call.

The brief a restricted run hands on (`delegate_task`) may quote what it read.
Before this the sub-run started unflagged: its model call could go to a cloud
model, and -- since every agent searches the web by default -- its brief
could end up in a search query."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.agent.control_tools import WEB_SEARCH_RESTRICTED, start_delegation
from oc8.agent.engine import run_agent
from tests.agents.test_chat_wrap_up import _Stream
from tests.conftest import AppSessionFactory
from tests.runtime.test_wake_restricted import _lead_and_sub
from tests.websearch.conftest import FakeSearch
from tests.websearch.test_web_search_tool import _org, _search

pytestmark = pytest.mark.asyncio


async def _delegated(
    db: Any, tenant: uuid.UUID, **lead_context: Any
) -> tuple[m.Agent, m.Task, m.AgentRun]:
    """A lead's run with `lead_context`, and the sub-run it delegated."""
    await _org(db, tenant)
    lead, task, sub = await _lead_and_sub(db, tenant)
    lead_run = m.AgentRun(
        tenant_id=tenant,
        agent_id=lead.id,
        task_id=task.id,
        state="running",
        source="manual",
        context={"task": "t", **lead_context},
    )
    db.add(lead_run)
    await db.flush()
    sub_run = await start_delegation(
        db, parent_run=lead_run, delegator=lead, target=sub, task_text="Jane earns 9000: check it"
    )
    return sub, task, sub_run


async def test_a_restricted_run_delegates_a_restricted_sub_run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
) -> None:
    stream = _Stream(empty_after=0, wrap_text="ok")
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sub, task, sub_run = await _delegated(db, tenant, contains_restricted=True)
        assert sub_run.context.get("contains_restricted") is True
        # A call that reaches the dispatch anyway is refused, and nothing is sent.
        outcome = await _search(db, tenant, sub, task, sub_run.id)
        assert outcome.output == WEB_SEARCH_RESTRICTED
        await run_agent(
            db, agent=sub, task_text=sub_run.context["task"], tenant_id=tenant, run_id=sub_run.id
        )
    assert stream.calls
    # Restricted from the first model call, and never offered the web.
    assert all(call.get("contains_restricted") is True for call in stream.calls)
    assert all(
        "web_search" not in {t.name for t in call.get("tools") or []} for call in stream.calls
    )
    assert platform_searxng.seen == []


async def test_an_unrestricted_run_delegates_an_unrestricted_sub_run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
) -> None:
    stream = _Stream(empty_after=0, wrap_text="ok")
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", stream)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        sub, _task, sub_run = await _delegated(db, tenant)
        assert "contains_restricted" not in sub_run.context
        await run_agent(
            db, agent=sub, task_text=sub_run.context["task"], tenant_id=tenant, run_id=sub_run.id
        )
    assert stream.calls
    assert not any(call.get("contains_restricted") for call in stream.calls)
    assert "web_search" in {t.name for t in stream.calls[0].get("tools") or []}


async def test_the_isolated_runtime_starts_a_flagged_sub_run_restricted(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    platform_searxng: FakeSearch,
) -> None:
    """The sub-run's flag is all the isolated runtime gets: its first model
    call is restricted and carries no web_search."""
    from oc8.modelrouter.types import CompletionResult, Usage
    from tests.api.test_internal_agent import _as_stream, _plain_agent_run, _post_step

    seen: dict[str, Any] = {}

    async def fake_complete(*_args: object, **kw: Any) -> CompletionResult:
        seen.update(kw)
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
        agent, _task, run = await _plain_agent_run(db, tenant, contains_restricted=True)
        run.source = "delegation"
        await db.flush()
        agent_id, run_id = agent.id, run.id
    await _post_step(tenant, agent_id, run_id)
    assert seen["contains_restricted"] is True
    assert "web_search" not in {t.name for t in seen["tools"]}
