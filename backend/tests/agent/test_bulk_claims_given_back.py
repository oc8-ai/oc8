"""A bulk create that provably created nothing does not use up the run's
blast radius, so its corrected retry runs. One whose outcome is not known
does: the records may be there.

On the real Odoo capa's declarations, through the engine, the isolated
runtime's `/tool`, the tool gateway and the re-run of a call that asked.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from tests.agent import test_bulk_guardrails as bulk
from tests.agent import test_guardrail_runtime_parity as parity
from tests.agent.test_guardrail_runtime_parity import OPEN, Case
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.blast_radius import LIMITS_KEY, RECORDS_PER_RUN
from oc8.agent.elicitation import ElicitationNeeded
from oc8.agent.mcp_client import McpToolError
from oc8.agent.mcp_pool import McpThrottled, mark_not_reached
from oc8.modelrouter import ToolCall

pytestmark = pytest.mark.asyncio

_tool_server = bulk._tool_server
_declared_recipients = bulk._declared_recipients
_odoo = bulk._odoo

RUNTIMES = ["engine", "tool", "gateway"]
Call = tuple[str, dict[str, Any]]

#: Raised by the tool server on the next calls, None for an answer.
_NEXT: list[BaseException | None] = []


@pytest.fixture(autouse=True)
def _failing_server(monkeypatch: pytest.MonkeyPatch, _odoo: None) -> None:
    async def _answer(name: str, arguments: dict[str, Any]) -> str:
        parity._Server.calls.append(name)
        failure = _NEXT.pop(0) if _NEXT else None
        if failure is not None:
            raise failure
        return f"{name} ok"

    _NEXT.clear()
    monkeypatch.setattr(parity._Server, "answer", staticmethod(_answer))


def _nothing() -> McpToolError:
    return McpToolError("Invalid field 'nme' on crm.lead", nothing_changed=True)


def _leads(count: int, field: str = "name") -> Call:
    records = [{field: str(i)} for i in range(count)]
    return "create_records", {"model": "crm.lead", "records": records}


def _case(limit: int, *rules: dict[str, Any]) -> Case:
    frame = {"tools": {"mail": OPEN}, LIMITS_KEY: {RECORDS_PER_RUN: limit}}
    return Case("back", list(rules), _leads(1), "run", offered=True, frame=frame)


async def _claims(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[str]:
    async with app_session(tenant) as db:
        return list((await db.execute(select(m.RecordClaim.record_ref))).scalars())


async def _in_one_run(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    case: Case,
    *calls: Call,
) -> tuple[list[bool], list[str]]:
    """Whether each call worked, and the records the run holds after them."""
    tenant = uuid.uuid4()
    parity._Server.calls = []
    if runtime == "engine":
        turns = [
            parity._turn(ToolCall(id=f"c{i}", name=name, arguments=arguments))
            for i, (name, arguments) in enumerate(calls)
        ]
        model = parity._Model([*turns, parity._turn()])
        monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
        async with app_session(tenant) as db:
            agent, conn = await parity._seed(db, tenant, case)
            run = m.AgentRun(
                tenant_id=tenant, agent_id=agent.id, state="running", context=dict(NOBODY_ASKED)
            )
            db.add(run)
            await db.flush()
            result = await parity.run_agent(
                db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run.id
            )
        texts = [str(c["result"]) for c in result.tool_calls]
        return [" ok" in t for t in texts], await _claims(app_session, tenant)

    async with app_session(tenant) as db:
        agent, _conn, run = await parity._isolated_run(db, tenant, case)
        agent_id, run_id = agent.id, run.id
    token = parity._agent_token(tenant, agent_id, run_id)
    worked = []
    for i, (name, arguments) in enumerate(calls):
        if runtime == "tool":
            path = f"/api/v1/internal/agent/{run_id}/tool"
            body = {"id": f"c{i}", "name": name, "arguments": arguments}
        else:
            path = "/mcp"
            params = {"name": name, "arguments": arguments}
            body = {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": params}
        code, answer = await parity._post(token, path, body)
        assert code == 200, answer
        text = answer["output"] if runtime == "tool" else answer["result"]["content"][0]["text"]
        worked.append(f"{name} ok" in text)
    return worked, await _claims(app_session, tenant)


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize("failure", ["refused", "not sent"])
async def test_a_corrected_create_runs_after_one_that_created_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, runtime: str, failure: str
) -> None:
    _NEXT[:] = [_nothing() if failure == "refused" else mark_not_reached(RuntimeError("down"))]
    worked, claims = await _in_one_run(
        app_session, monkeypatch, runtime, _case(5), _leads(5, "nme"), _leads(5)
    )
    assert worked == [False, True]
    assert len(claims) == 5


@pytest.mark.parametrize("runtime", RUNTIMES)
@pytest.mark.parametrize(
    "failure",
    [
        # The text is not read: only the structured signal counts.
        McpToolError("Nothing was changed"),
        TimeoutError("no answer"),
        ConnectionError("lost"),
        McpThrottled("mail", 1),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_an_unknown_outcome_still_counts(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    failure: Exception,
) -> None:
    _NEXT[:] = [failure]
    worked, claims = await _in_one_run(
        app_session, monkeypatch, runtime, _case(5), _leads(5, "nme"), _leads(5)
    )
    assert worked == [False, False]
    assert parity._Server.calls == ["create_records"]
    assert len(claims) == 5


@pytest.mark.parametrize("runtime", RUNTIMES)
async def test_the_claims_of_other_calls_stay(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    """The same create again is another call: the first may have worked. And a
    record that exists stays with the run that works on it."""
    update = {"model": "crm.lead", "record_ids": [1, 2], "values": {"color": 1}}
    _NEXT[:] = [TimeoutError("no answer"), _nothing(), _nothing(), _nothing()]
    worked, claims = await _in_one_run(
        app_session,
        monkeypatch,
        runtime,
        _case(20),
        _leads(3),
        _leads(3),
        _leads(4, "nme"),
        ("update_records", update),
    )
    assert worked == [False] * 4
    assert len(parity._Server.calls) == 4
    assert len([c for c in claims if c.startswith("new:")]) == 3
    assert sorted(c for c in claims if not c.startswith("new:")) == ["1", "2"]


@pytest.mark.parametrize("runtime", RUNTIMES)
async def test_a_create_a_later_gate_refuses_counts_nothing(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, runtime: str
) -> None:
    rule = bulk._on("create_record", None, limit={"max": 3, "per": "day"})
    worked, claims = await _in_one_run(
        app_session, monkeypatch, runtime, _case(5, rule), _leads(4), _leads(3)
    )
    assert worked == [False, True]
    assert len(claims) == 3


@pytest.mark.parametrize("runtime", ["engine", "tool"])
@pytest.mark.parametrize("known", [True, False])
async def test_the_rerun_of_a_call_that_asked(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, runtime: str, known: bool
) -> None:
    """It claimed its records before it asked; the re-run settles them."""
    _NEXT[:] = [ElicitationNeeded("Which team?"), _nothing() if known else TimeoutError("late")]
    parity._Server.calls = []
    tenant = uuid.uuid4()
    case, (name, arguments) = _case(5), _leads(5)
    model = parity._Model([parity._turn(ToolCall(id="c", name=name, arguments=arguments))])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
    async with app_session(tenant) as db:
        agent, conn, run = await parity._isolated_run(db, tenant, case)
        agent_id, conn_id, run_id = agent.id, conn.id, run.id

    async def _leg() -> None:
        async with app_session(tenant) as db:
            agent, conn = await db.get(m.Agent, agent_id), await db.get(m.McpConnection, conn_id)
            assert agent is not None
            await parity.run_agent(
                db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, run_id=run_id
            )

    if runtime == "engine":
        await _leg()
    else:
        code, _body = await parity._post(
            parity._agent_token(tenant, agent_id, run_id),
            f"/api/v1/internal/agent/{run_id}/tool",
            {"id": "c", "name": name, "arguments": arguments},
        )
        assert code == 200
    assert len(await _claims(app_session, tenant)) == 5

    async with app_session(tenant) as db:
        held = await db.get(m.AgentRun, run_id)
        assert held is not None and held.context["pending_elicitation"]
        answered = [{"question": "Which team?", "answer": "Sales"}]
        held.context = {**held.context, "clarifications": answered}
        if runtime == "tool":
            await db.flush()
            await _finish(db, held)
    if runtime == "engine":
        await _leg()
    assert parity._Server.calls.count(name) == 2
    assert len(await _claims(app_session, tenant)) == (0 if known else 5)


async def _finish(db: Any, run: m.AgentRun) -> None:
    from oc8.api.v1 import internal_agent

    agent, dept, _conn, pinned = await internal_agent._load(db, run)
    await internal_agent._finish_elicitation(
        db, run, dept, dict(run.context), [], agent=agent, pinned=pinned, active_skills=[]
    )
