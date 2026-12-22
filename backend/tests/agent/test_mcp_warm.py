"""A run's MCP sessions open concurrently, and a shared account's session is
kept warm for the next run (oc8.agent.mcp_warm)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from tests.agent.test_engine_parallel_reads import _fixture, _ScriptedStream, _turn
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent import mcp_warm
from oc8.agent.engine import run_agent
from oc8.agent.mcp_client import McpToolError
from oc8.modelrouter import NeutralTool, ToolCall

pytestmark = pytest.mark.asyncio


class _Fake:
    """A session whose handshake takes `delay_s`; counts what happens to it."""

    opened: list[_Fake] = []

    def __init__(self, delay_s: float = 0.0, *, fail: bool = False) -> None:
        self.delay_s = delay_s
        self.fail = fail
        self.entered = 0
        self.closed = 0
        self.ping_ok = True
        self.tools = [NeutralTool(name="read_a", description="", parameters={"type": "object"})]

    async def __aenter__(self) -> _Fake:
        await asyncio.sleep(self.delay_s)
        if self.fail:
            raise RuntimeError("bridge refused")
        self.entered += 1
        _Fake.opened.append(self)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.closed += 1

    async def ping(self) -> None:
        if not self.ping_ok:
            raise RuntimeError("gone")

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "boom":
            raise RuntimeError("pipe broke")
        if name == "refused":
            raise McpToolError("unknown field")
        return "ok"


@pytest.fixture(autouse=True)
async def _clean_pool() -> AsyncIterator[None]:
    _Fake.opened = []
    await mcp_warm.close_all()
    yield
    await mcp_warm.close_all()


def _factory(**kw: Any) -> Any:
    async def make() -> _Fake:
        return _Fake(**kw)

    return make


async def test_sessions_of_a_run_open_concurrently() -> None:
    conns = ["a", "b", "c"]
    prepared = [(c, _Fake(delay_s=0.3), None) for c in conns]
    started = time.monotonic()
    startup = mcp_warm.StartupSessions(prepared)
    opened = await startup.claim()
    took = time.monotonic() - started
    await startup.aclose()

    assert [o.conn for o in opened] == conns
    assert all(o.session is not None for o in opened)
    assert took < 0.6, f"three 0.3 s handshakes took {took:.2f} s -- not concurrent"
    assert all(s.closed == 1 for _, s, _ in prepared), "a private session closes after the run"


async def test_a_failing_connection_is_reported_and_the_others_still_open() -> None:
    refused = RuntimeError("no account")
    prepared = [
        ("a", _Fake(), None),
        ("b", None, refused),
        ("c", _Fake(fail=True), None),
    ]
    startup = mcp_warm.StartupSessions(prepared)
    opened = await startup.claim()
    await startup.aclose()

    assert opened[0].session is not None
    assert opened[1].error is refused
    assert isinstance(opened[2].error, RuntimeError)


async def test_closing_before_the_claim_leaves_nothing_open() -> None:
    slow = _Fake(delay_s=5)
    startup = mcp_warm.StartupSessions([("a", slow, None)])
    await asyncio.sleep(0.01)
    await startup.aclose()
    assert slow.entered == 0


async def test_a_shared_session_is_reused_by_the_next_lease() -> None:
    conn = uuid.uuid4()
    for _ in range(3):
        async with mcp_warm.WarmLease(conn, "fp", _factory()) as lease:
            assert await lease.call("read_a", {}) == "ok"
    assert len(_Fake.opened) == 1, "one handshake for three runs"
    assert _Fake.opened[0].closed == 0, "kept warm"


async def test_two_leases_at_once_never_share_a_session() -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "fp", _factory()) as one:
        async with mcp_warm.WarmLease(conn, "fp", _factory()) as two:
            assert one.session is not two.session


async def test_a_changed_environment_starts_fresh_and_closes_the_old() -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "old", _factory()):
        pass
    async with mcp_warm.WarmLease(conn, "new", _factory()) as lease:
        assert lease.session is _Fake.opened[1]
    assert _Fake.opened[0].closed == 1


async def test_a_session_that_broke_is_not_lent_again() -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "fp", _factory()) as lease:
        with pytest.raises(RuntimeError):
            await lease.call("boom", {})
    async with mcp_warm.WarmLease(conn, "fp", _factory()):
        pass
    assert len(_Fake.opened) == 2
    assert _Fake.opened[0].closed == 1


async def test_a_tool_level_error_keeps_the_session() -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "fp", _factory()) as lease:
        with pytest.raises(McpToolError):
            await lease.call("refused", {})
    async with mcp_warm.WarmLease(conn, "fp", _factory()):
        pass
    assert len(_Fake.opened) == 1


async def test_an_idle_session_that_does_not_answer_is_replaced() -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "fp", _factory()):
        pass
    _Fake.opened[0].ping_ok = False
    async with mcp_warm.WarmLease(conn, "fp", _factory()) as lease:
        assert lease.session is _Fake.opened[1]
    assert _Fake.opened[0].closed == 1


async def test_an_aged_session_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = uuid.uuid4()
    async with mcp_warm.WarmLease(conn, "fp", _factory()):
        pass
    monkeypatch.setattr(mcp_warm, "MAX_AGE", -1.0)
    async with mcp_warm.WarmLease(conn, "fp", _factory()):
        pass
    assert len(_Fake.opened) == 2
    assert _Fake.opened[0].closed == 1


async def _two_runs(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    *,
    people: tuple[str | None, str | None] = (None, None),
) -> None:
    """Two runs of one agent on one connection, the bridge faked at the class
    every caller constructs (`open_tool_session`). `people`: whom each run
    acts for (a member's subject), None for nobody."""
    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", lambda *a, **k: _Fake())
    monkeypatch.setattr(
        "oc8.agent.engine.stream_completion_with_fallback",
        _ScriptedStream(
            [
                _turn("", ToolCall(id="c1", name="read_a", arguments={})),
                _turn("Done."),
                _turn("", ToolCall(id="c2", name="read_a", arguments={})),
                _turn("Done again."),
            ]
        ),
    )
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _fixture(db, tenant, tool_scopes={"read": ["read_a"]})
        members: dict[str, uuid.UUID] = {}
        for subject in {p for p in people if p is not None}:
            row = m.OrgMember(
                tenant_id=tenant,
                subject=subject,
                subject_uuid=uuid.uuid4(),
                display_name=subject,
                email=subject,
            )
            db.add(row)
            await db.flush()
            members[subject] = row.id
        for person in people:
            context: dict[str, Any] = {"task": "go"}
            if person is not None:
                context["on_behalf_of"] = str(members[person])
            run = m.AgentRun(
                tenant_id=tenant,
                agent_id=agent.id,
                state="running",
                source="manual",
                context={**NOBODY_ASKED, **context},
            )
            db.add(run)
            await db.flush()
            result = await run_agent(
                db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run.id
            )
            assert result.status == "done", result.output
            assert result.tool_calls[0]["state"] == "done", result.tool_calls


async def test_the_engine_reuses_a_shared_accounts_session_across_runs(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_runs(app_session, monkeypatch)
    assert len(_Fake.opened) == 1, "the second run borrowed the warm session"
    assert _Fake.opened[0].closed == 0


async def test_the_engine_never_lends_a_persons_session_to_another_person(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person is part of the warm session's key: a run for Ben never
    borrows the session a run for Anna left warm."""
    await _two_runs(app_session, monkeypatch, people=("anna@acme.test", "ben@acme.test"))
    assert len(_Fake.opened) == 2, "each person's run opened its own"


async def test_the_engine_lends_a_persons_session_to_their_next_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _two_runs(app_session, monkeypatch, people=("anna@acme.test", "anna@acme.test"))
    assert len(_Fake.opened) == 1, "her second run borrowed her warm session"
    assert _Fake.opened[0].closed == 0
