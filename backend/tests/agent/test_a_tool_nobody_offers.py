"""A call to a tool the turn was not offered: made up, of a system that is blocked, or whose
login is gone. It used to be decided as a call of the run's first system: a card named that one,
and the yes to it carried nothing out. There is no card for it, on any of the three doors."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import func, select
from tests.agent.test_engine_direct_access import _copilot, _patch, _run
from tests.agent.test_engine_parallel_reads import _RecordingServer, _turn
from tests.api.test_internal_agent import _mcp_backed_run, _post_tool
from tests.api.test_mcp_gateway import _FakeMcp, _rpc, _seed, _token
from tests.conftest import AppSessionFactory
from tests.copilot.direct_access_helpers import chat_run, direct_office, grant

from oc8 import models as m
from oc8.agent.tool_routing import may_be_of
from oc8.modelrouter import ToolCall
from oc8.runtime.run_context import merge_context

NAMES = ["other.change_it", "change_it"]


async def _cards(db: Any) -> int:
    held = m.ApprovalRequest.action_type == "tool_send"
    return await db.scalar(select(func.count()).select_from(m.ApprovalRequest).where(held)) or 0


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("parallel", [False, True])
async def test_the_engine_opens_no_card_and_says_so(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, name: str, parallel: bool
) -> None:
    recorder = _RecordingServer(delay_s=0)
    _opened, _bus, stream = _patch(
        monkeypatch,
        recorder,
        [
            _turn("", ToolCall(id="c1", name=name, arguments={"id": 7})),
            _turn("", ToolCall(id="c2", name="search_records", arguments={"q": "x"})),
            _turn("done"),
        ],
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        office = await direct_office(db, tenant)
        await grant(db, office)
        agent = await _copilot(db, office, parallel=parallel)
        result = await _run(db, office, agent, await chat_run(db, office))
        assert await _cards(db) == 0
    async with app_session(tenant) as db:  # an event is written with the commit
        direct = m.AuditEvent.action == "direct_access.call"
        used = await db.scalar(select(func.count()).select_from(m.AuditEvent).where(direct))
    assert result.status == "done"
    # The system it does have is as it was.
    assert [each for each, _s, _e in recorder.windows] == ["search_records"]
    assert used == 1
    assert f"unknown tool '{name}'" in stream.sent[1].replace("\\", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
async def test_the_gateway_opens_no_card(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _FakeMcp.calls = []
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _FakeMcp)
    tenant = uuid.uuid4()
    asks = {
        "tools": {"odoo": {"enabled": True, "read": True, "modify": True, "approval_eur": 3000}},
        "approval_eur": 3000,
    }
    async with app_session(tenant) as db:
        agent_id, run_id, _task = await _seed(db, tenant, frame=asks)
    token = _token(tenant, agent_id, run_id)
    _code, body = await _rpc(
        token, "tools/call", {"name": name, "arguments": {"amount_total": 9000}}
    )
    assert body["result"]["isError"] is True
    assert f"unknown tool '{name}'" in body["result"]["content"][0]["text"]
    assert _FakeMcp.calls == []
    async with app_session(tenant) as db:
        assert await _cards(db) == 0
        run = await db.get_one(m.AgentRun, run_id)
        assert "isolated_result" not in run.context


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("empty", [False, True])
async def test_the_isolated_loop_opens_no_card(
    app_session: AppSessionFactory, name: str, empty: bool
) -> None:
    """Also when the listing came back empty: then the run has no tool of a system at all."""
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent_id, run_id = await _mcp_backed_run(db, tenant)
        run = await db.get_one(m.AgentRun, run_id)
        listed = {"name": "create_record", "description": "", "parameters": {}}
        await merge_context(db, run, {"tool_schemas": [] if empty else [listed]})
    code, body = await _post_tool(tenant, agent_id, run_id, name, {"id": 7})
    assert code == 200, body
    assert f"unknown tool '{name}'" in str(body), body
    async with app_session(tenant) as db:
        assert await _cards(db) == 0


@pytest.mark.parametrize(
    ("name", "may_be"),
    [
        ("change_it", True),
        ("odoo__change_it", True),
        ("odoo.change_it", True),
        ("other__change_it", False),
        ("other.change_it", False),
    ],
)
def test_a_name_that_addresses_another_system_is_not_of_the_one_that_was_not_listed(
    name: str, may_be: bool
) -> None:
    """The reason that one could not be listed for is no answer to such a call."""
    assert may_be_of(name, "odoo") is may_be
