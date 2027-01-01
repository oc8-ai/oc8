"""The transcript of an isolated run is stored with the run. A password a note is refused for
is not in it, neither from what the model said nor from what the shell sent back."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.modelrouter.types import CompletionChunk, ToolCallDelta, Usage
from tests.api.test_internal_agent import _plain_agent_run, _post_step, _post_tool
from tests.conftest import AppSessionFactory

pytestmark = pytest.mark.asyncio

VALUE = "Xk9#mQ2vLp8w"
NOTE = {"tier": "agent", "title": "Password", "content": VALUE}


async def test_the_stored_transcript_has_no_password(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def said(*args: object, **kw: Any) -> Any:
        given = json.dumps(NOTE)
        call = ToolCallDelta(index=0, id="c1", name="memory_write", arguments_fragment=given)
        yield CompletionChunk(tool_calls=[call], provider="fake", model="fake")
        yield CompletionChunk(usage=Usage(5, 2), stop_reason="tool_use")

    monkeypatch.setattr("oc8.api.v1.internal_agent.stream_completion_with_fallback", said)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _task, run = await _plain_agent_run(db, tenant)
        agent_id, run_id = agent.id, run.id

    async def stored() -> str:
        async with app_session(tenant) as db:
            context = (await db.get_one(m.AgentRun, run_id)).context or {}
            assert "memory_write" in str(context["transcript"])
            return str(context)

    body = await _post_step(tenant, agent_id, run_id)
    assert body["tool_calls"][0]["arguments"] == NOTE, "the shell sends back what was said"
    assert VALUE not in await stored()
    # Six times: from the fifth on he is told what he repeats.
    for _ in range(6):
        code, body = await _post_tool(tenant, agent_id, run_id, "memory_write", dict(NOTE))
        assert code == 200, body
        assert VALUE not in body["output"]
    assert VALUE not in await stored()
