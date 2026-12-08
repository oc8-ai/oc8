"""Both runtimes decide a connection call identically from the agent's rules.

For every case the same agent -- the same rules, statuses, basic setting and
connection -- is run through the in-process engine (`run_agent`), the
isolated runtime's `/tool` and its held-call re-run (`_held_call_verdict`),
and the effect, the offer and the usage limit must agree. A personal agent's
closed admin frame holds in all of them and in the tool gateway.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import AppSessionFactory

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.guardrails.model import GuardrailRule, rule_hash
from oc8.modelrouter import CompletionResult, NeutralTool, ToolCall, Usage, chunk_from_result

pytestmark = pytest.mark.asyncio

OPEN = {"enabled": True, "read": True, "modify": True}
TOOLS = ["mail_get", "mail_draft", "mail_send", "mail_delete"]
SCOPES = {"read": ["mail_get"], "modify": ["mail_draft", "mail_send", "mail_delete"]}
CONFIG: dict[str, Any] = {
    "command": "x",
    "args": [],
    "outward_tools": ["mail_send"],
    "destructive_tools": ["mail_delete"],
    "value_spec": {"direct_fields": ["amount"]},
    # Every write goes without a prior read: the B gate's read-before-write
    # rule is not what this file compares.
    "read_before_write": False,
}
SCHEMA = {
    "type": "object",
    "properties": {
        "amount": {"type": "number"},
        "to": {"type": "string"},
        "model": {"type": "string"},
        "record_id": {"type": "integer"},
    },
}
#: A record-addressed send whose record the run has never read.
UNREAD = {
    "read_before_write": True,
    "focus_spec": {"entity_field": "model", "id_fields": ["record_id"]},
}


def _rule(rid: str, scope: dict[str, Any], state: str | None, **extra: Any) -> dict[str, Any]:
    return {"id": rid, "scope": scope, "state": state, "accepted": True, **extra}


@dataclass(frozen=True)
class Case:
    id: str
    rules: list[dict[str, Any]]
    call: tuple[str, dict[str, Any]]
    effect: str  # run | park | deny
    offered: bool
    basic: str = "ausgewogen"
    #: Rule ids left without a check status (not yet in effect).
    pending: frozenset[str] = frozenset()
    #: How often the call is made; the effect is the last one's.
    times: int = 1
    frame: dict[str, Any] = field(default_factory=lambda: {"tools": {"mail": OPEN}})
    #: Merged into the connection's config.
    config: dict[str, Any] = field(default_factory=dict)
    #: The model is told why (a substring of the refusal), where it matters.
    says: str = ""


VALUE_RULE = _rule(
    "v1",
    {"connection": "mail"},
    "approval",
    conditions=[
        {
            "field": {"source": "capa", "key": "value_eur"},
            "type": "number",
            "op": "lte",
            "value": 5000,
            "then": "auto",
        }
    ],
)

CASES = [
    Case(
        "unread_record_outward",
        [],
        ("mail_send", {"model": "crm.lead", "record_id": 7}),
        "deny",
        offered=True,
        config=UNREAD,
        says="you have not read",
    ),
    Case(
        "never",
        [_rule("n1", {"connection": "mail", "tool": "mail_send"}, "never")],
        ("mail_send", {"to": "a@b.de"}),
        "deny",
        offered=False,
    ),
    Case(
        "pending_auto",
        [_rule("p1", {"connection": "mail", "tool": "mail_send"}, "auto")],
        ("mail_send", {"to": "a@b.de"}),
        "park",
        offered=True,
        basic="selbststaendig",
        pending=frozenset({"p1"}),
    ),
    Case("value_under", [VALUE_RULE], ("mail_send", {"amount": 4000}), "run", offered=True),
    Case("value_over", [VALUE_RULE], ("mail_send", {"amount": 6000}), "park", offered=True),
    Case("value_missing", [VALUE_RULE], ("mail_send", {}), "park", offered=True),
    Case("vorsichtig_write", [], ("mail_draft", {}), "park", offered=True, basic="vorsichtig"),
    Case("ausgewogen_outward", [], ("mail_send", {"to": "a@b.de"}), "park", offered=True),
    Case(
        "selbststaendig_outward",
        [],
        ("mail_send", {"to": "a@b.de"}),
        "run",
        offered=True,
        basic="selbststaendig",
    ),
    Case(
        "selbststaendig_destructive",
        [],
        ("mail_delete", {"id": 1}),
        "park",
        offered=True,
        basic="selbststaendig",
    ),
    Case(
        "limit_one_a_day",
        [_rule("l1", {"connection": "mail"}, None, limit={"max": 1, "per": "day"})],
        ("mail_get", {}),
        "deny",
        offered=True,
        times=2,
    ),
]

PERSONAL = Case(
    "personal_admin_floor",
    [_rule("a1", {"connection": "mail", "tool": "mail_send"}, "auto")],
    ("mail_send", {"to": "a@b.de"}),
    "deny",
    offered=False,
    basic="selbststaendig",
    frame={"closed": True, "tools": {"mail": {**OPEN, "only": ["mail_get"]}}},
)


# --------------------------------------------------------------------- seeding


async def _seed(db: Any, tenant: uuid.UUID, case: Case) -> tuple[m.Agent, m.McpConnection]:
    # A closed frame is what makes a personal department's limits the admin
    # floor (`oc8.guardrails.runtime`); the department's kind adds nothing.
    personal = case.frame.get("closed") is True
    dept = m.Department(tenant_id=tenant, name=f"D-{uuid.uuid4().hex[:6]}", frame=case.frame)
    db.add(dept)
    await db.flush()
    agent = m.Agent(
        tenant_id=tenant,
        department_id=dept.id,
        name="Mila",
        mission="m",
        status="running",
        narrowing={"tools": {"mail": OPEN}} if personal else {},
        # The missing-facts check before an outward call asks the model once
        # more; it is the same in both runtimes and not what is compared here.
        definition={"clarify_before_irreversible": False},
        presentation={},
        guardrails={"schema_version": 1, "basic": case.basic, "rules": case.rules},
    )
    db.add(agent)
    await db.flush()
    for raw in case.rules:
        if raw["id"] in case.pending:
            continue
        db.add(
            m.AgentGuardrailRuleStatus(
                tenant_id=tenant,
                agent_id=agent.id,
                rule_id=raw["id"],
                rule_hash=rule_hash(GuardrailRule.model_validate(raw)),
                check="checkable",
            )
        )
    conn = m.McpConnection(
        tenant_id=tenant,
        department_id=dept.id,
        name="mail",
        transport="stdio",
        server_url="stdio://mail",
        connected=True,
        config={**CONFIG, **case.config},
        scopes=SCOPES,
    )
    db.add(conn)
    await db.flush()
    return agent, conn


def _neutral() -> list[NeutralTool]:
    return [NeutralTool(name=n, description=n, parameters=SCHEMA) for n in TOOLS]


def _listing() -> list[dict[str, Any]]:
    return [{"name": n, "description": n, "inputSchema": SCHEMA} for n in TOOLS]


class _Server:
    """The connection's tool server, shared by every path."""

    calls: list[str] = []

    def __init__(self, *_a: Any, **_kw: Any) -> None:
        self.tools = _neutral()

    async def __aenter__(self) -> _Server:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        type(self).calls.append(name)
        return f"{name} ok"


@pytest.fixture(autouse=True)
def _tool_server(monkeypatch: pytest.MonkeyPatch) -> None:
    _Server.calls = []

    async def _pool_call(_cid: uuid.UUID, *, tool: str, **_kw: Any) -> str:
        _Server.calls.append(tool)
        return f"{tool} ok"

    async def _pool_tools(_cid: uuid.UUID, **_kw: Any) -> list[NeutralTool]:
        return _neutral()

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Server)
    monkeypatch.setattr("oc8.agent.mcp_pool.call", _pool_call)
    monkeypatch.setattr("oc8.agent.mcp_pool.tools", _pool_tools)


# --------------------------------------------------------------- the engine


class _Model:
    def __init__(self, script: list[CompletionResult]) -> None:
        self.script = script
        self.offered: list[set[str]] = []

    def __call__(self, *_a: Any, **kw: Any) -> Any:
        self.offered.append({t.name for t in kw.get("tools") or []})
        turn = self.script.pop(0)

        async def _gen() -> Any:
            yield chunk_from_result(turn)

        return _gen()


def _turn(*calls: ToolCall) -> CompletionResult:
    return CompletionResult(
        text="" if calls else "fertig",
        tool_calls=list(calls),
        usage=Usage(tokens_in=1, tokens_out=1),
        stop_reason="tool_use" if calls else "stop",
        provider="fake",
        model="fake",
    )


async def _cards(app_session: AppSessionFactory, tenant: uuid.UUID) -> list[dict[str, Any]]:
    """The payloads of the cards a run raised."""
    async with app_session(tenant) as db:
        rows = (
            await db.execute(select(m.ApprovalRequest).where(m.ApprovalRequest.tenant_id == tenant))
        ).scalars()
        return [dict(row.payload or {}) for row in rows]


async def _engine(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
    cards: list[dict[str, Any]] | None = None,
) -> tuple[str, bool]:
    name, arguments = case.call
    model = _Model(
        [_turn(ToolCall(id=f"c{i}", name=name, arguments=arguments)) for i in range(case.times)]
        + [_turn()]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _seed(db, tenant, case)
        result = await run_agent(db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn)
    if cards is not None:
        cards += await _cards(app_session, tenant)
    reached = _Server.calls.count(name)
    if case.says:
        assert case.says in str(result.tool_calls[-1].get("result")), result.tool_calls
    if result.status == "waiting_for_approval":
        effect = "park"
    elif reached == case.times:
        effect = "run"
    else:
        effect = "deny"
    return effect, name in model.offered[0]


# ----------------------------------------------------- the isolated runtime


def _agent_token(tenant: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID) -> str:
    from oc8.auth import get_identity_provider

    return get_identity_provider().mint(
        tenant_id=tenant,
        subject=f"agent:{agent_id}",
        role="agent_default",
        kind="agent",
        scopes=[f"run:{run_id}"],
    )


async def _isolated_run(
    db: Any, tenant: uuid.UUID, case: Case
) -> tuple[m.Agent, m.McpConnection, m.AgentRun]:
    agent, conn = await _seed(db, tenant, case)
    task = m.Task(
        tenant_id=tenant,
        department_id=agent.department_id,
        assigned_agent_id=agent.id,
        title="t",
        state="in_progress",
    )
    db.add(task)
    await db.flush()
    run = m.AgentRun(
        tenant_id=tenant,
        agent_id=agent.id,
        task_id=task.id,
        state="running",
        context={
            "task": "x",
            "mcp_connection_id": str(conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": ["mail"],
            "tool_schemas": _listing(),
            "tool_gate_specs": {n: {"inputSchema": SCHEMA} for n in TOOLS},
        },
    )
    db.add(run)
    await db.flush()
    return agent, conn, run


async def _post(token: str, path: str, body: dict[str, Any]) -> tuple[int, Any]:
    from oc8.main import create_app

    app = create_app()
    async with LifespanManager(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(path, json=body, headers={"Authorization": f"Bearer {token}"})
            return r.status_code, (r.json() if r.content else None)


async def _isolated(
    app_session: AppSessionFactory, case: Case, cards: list[dict[str, Any]] | None = None
) -> tuple[str, str, bool]:
    from oc8.api.v1 import internal_agent

    name, arguments = case.call
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn, run = await _isolated_run(db, tenant, case)
        agent_id, run_id = agent.id, run.id
    token = _agent_token(tenant, agent_id, run_id)
    status = ""
    for i in range(case.times):
        code, body = await _post(
            token,
            f"/api/v1/internal/agent/{run_id}/tool",
            {"id": f"c{i}", "name": name, "arguments": arguments},
        )
        assert code == 200, body
        status = body["status"]
        if case.says:
            assert case.says in body["output"], body
    if cards is not None:
        cards += await _cards(app_session, tenant)
    reached = _Server.calls.count(name)
    if status == "waiting_for_approval":
        tool_effect = "park"
    elif status == "ok" and reached == case.times:
        tool_effect = "run"
    else:
        tool_effect = "deny"

    async with app_session(tenant) as db:
        agent_row = await db.get(m.Agent, agent_id)
        run_row = await db.get(m.AgentRun, run_id)
        assert agent_row is not None and run_row is not None
        loaded_agent, dept, conn_row, pinned = await internal_agent._load(db, run_row)
        assert conn_row is not None
        guardrails = await internal_agent._guardrails(db, agent=agent_row, pinned=pinned, dept=dept)
        held, why, _on_approval = internal_agent._held_call_verdict(
            agent=loaded_agent,
            dept=dept,
            conn=conn_row,
            pinned=pinned,
            ctx={**run_row.context, "consumed_tool_approvals": []},
            tool=name,
            advertised=name,
            arguments=arguments,
            active_skills=[],
            guardrails=guardrails,
        )
        prepared = await internal_agent._prepare_connection_tools(
            db, run=run_row, dept=dept, conns=[conn_row], pinned=pinned
        )
    schemas, _routes, _unavailable, _res, _prompts = await internal_agent._list_connection_tools(
        prepared
    )
    held_effect = {"run": "run", "park": "park", "refuse": "deny"}[held]
    if case.says and held == "refuse":
        assert case.says in why, why
    return tool_effect, held_effect, name in {s["name"] for s in schemas}


# ------------------------------------------------------------------ the tests


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
async def test_runtime_parity(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    engine_effect, engine_offered = await _engine(app_session, monkeypatch, case)
    tool_effect, held_effect, isolated_offered = await _isolated(app_session, case)

    assert engine_effect == tool_effect == case.effect, (engine_effect, tool_effect)
    assert engine_offered == isolated_offered == case.offered
    if case.times == 1:
        # The held re-run decides a fresh call; a limit counts calls already made.
        assert held_effect == case.effect


_PARKED = [c for c in CASES if c.effect == "park"]


@pytest.mark.parametrize("case", _PARKED, ids=[c.id for c in _PARKED])
async def test_cards_offer_always_allow_alike(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    """Both runtimes store the same reason on a held call's card, so "Immer
    erlauben" is offered (or not) alike: only a plain write hold offers it."""
    from oc8.guardrails.card_rule import rule_offered

    engine_cards: list[dict[str, Any]] = []
    isolated_cards: list[dict[str, Any]] = []
    await _engine(app_session, monkeypatch, case, engine_cards)
    await _isolated(app_session, case, isolated_cards)
    (engine_card,) = engine_cards
    (isolated_card,) = isolated_cards

    def terms(payload: dict[str, Any]) -> tuple[Any, ...]:
        row = m.ApprovalRequest(
            tenant_id=uuid.uuid4(), agent_id=uuid.uuid4(), action_type="tool_send", payload=payload
        )
        return (
            payload.get("guardrail"),
            payload.get("risk_tier"),
            "connection_id" in payload,
            rule_offered(row),
        )

    assert terms(engine_card) == terms(isolated_card)
    assert terms(engine_card)[3] is (case.id == "vorsichtig_write")


async def _gateway(app_session: AppSessionFactory, case: Case) -> str:
    """The tool gateway's effect on the call: run, park or deny."""
    name, arguments = case.call
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn, run = await _isolated_run(db, tenant, case)
        agent_id, run_id = agent.id, run.id
    code, body = await _post(
        _agent_token(tenant, agent_id, run_id),
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert code == 200, body
    result = body["result"]
    if name in _Server.calls and not result["isError"]:
        return "run"
    text = result["content"][0]["text"]
    return "park" if "needs human approval" in text else "deny"


#: The cases the gateway decides alone. It has no B gate (no read-before-write)
#: and counts limits per request, so those cases stay with the two runtimes.
GATEWAY_CASES = [
    c
    for c in CASES
    if c.id
    in {
        "never",
        "pending_auto",
        "value_under",
        "value_over",
        "value_missing",
        "ausgewogen_outward",
        "selbststaendig_outward",
        "selbststaendig_destructive",
    }
]


@pytest.mark.parametrize("case", GATEWAY_CASES, ids=[c.id for c in GATEWAY_CASES])
async def test_gateway_parity(app_session: AppSessionFactory, case: Case) -> None:
    assert await _gateway(app_session, case) == case.effect


async def test_personal_agent_admin_limit_holds_in_both_runtimes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed personal frame without the tool, and the agent's own `auto`
    rule for it: the admin floor wins everywhere."""
    engine_effect, engine_offered = await _engine(app_session, monkeypatch, PERSONAL)
    tool_effect, held_effect, isolated_offered = await _isolated(app_session, PERSONAL)
    assert engine_effect == tool_effect == held_effect == "deny"
    assert not engine_offered and not isolated_offered
    assert await _gateway(app_session, PERSONAL) == "deny"


async def test_the_gateway_loads_the_rules_once_per_call(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolving the run's connections, listing again and the call itself
    share one context per `tools/call`."""
    from oc8.guardrails import runtime

    loads: list[uuid.UUID] = []
    real = runtime.load_guardrail_context

    async def _counting(*a: Any, **kw: Any) -> Any:
        loads.append(kw["agent_id"])
        return await real(*a, **kw)

    monkeypatch.setattr(runtime, "load_guardrail_context", _counting)
    case = next(c for c in CASES if c.id == "value_under")
    assert await _gateway(app_session, case) == "run"
    assert len(loads) == 1, loads


#: Held by the rules' euro condition, under a basic setting that would send it.
APPROVED_CASE = Case(
    "approved_over_value",
    [VALUE_RULE],
    ("mail_send", {"amount": 6000}),
    "run",
    offered=True,
    basic="selbststaendig",
)


def _clarify_spy(monkeypatch: pytest.MonkeyPatch, target: str) -> list[dict[str, Any]]:
    from oc8.agent.harness.stages import b_clarify

    seen: list[dict[str, Any]] = []

    def _spy(tier: str, **kw: Any) -> bool:
        seen.append({"tier": tier, **kw})
        return b_clarify.should_clarify(tier, **kw)

    monkeypatch.setattr(target, _spy)
    return seen


def _approval(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from oc8.agent.harness.calls import call_sig

    sig = call_sig(ToolCall(id="x", name=name, arguments=arguments))
    return {"sig": sig, "tool": name, "arguments": arguments, "decision": "approve"}


async def test_a_person_approved_call_is_not_clarified_again(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person approved exactly this call, which the agent's rules held:
    the missing-facts check before an outward call is for calls nobody was
    asked about, in both runtimes."""
    from oc8.runtime.approval_resume import Decisions

    name, arguments = APPROVED_CASE.call
    approval = _approval(name, arguments)

    engine_seen = _clarify_spy(monkeypatch, "oc8.agent.engine.should_clarify")
    model = _Model([_turn(ToolCall(id="c0", name=name, arguments=arguments)), _turn()])
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _seed(db, tenant, APPROVED_CASE)
        agent.definition = {}
        result = await run_agent(
            db,
            agent=agent,
            task_text="go",
            tenant_id=tenant,
            mcp_conn=conn,
            pre_decided=Decisions({"resolved_tool_approvals": [approval]}),
        )
    assert result.status != "waiting_for_approval", result
    assert _Server.calls.count(name) == 1
    assert engine_seen and not any(s["allowed_unasked"] for s in engine_seen), engine_seen

    isolated_seen = _clarify_spy(monkeypatch, "oc8.api.v1.internal_agent.should_clarify")
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn, run = await _isolated_run(db, tenant, APPROVED_CASE)
        agent.definition = {}
        run.context = {**run.context, "resolved_tool_approvals": [approval]}
        agent_id, run_id = agent.id, run.id
    code, body = await _post(
        _agent_token(tenant, agent_id, run_id),
        f"/api/v1/internal/agent/{run_id}/tool",
        {"id": "c0", "name": name, "arguments": arguments},
    )
    assert code == 200 and body["status"] == "ok", body
    assert isolated_seen and not any(s["allowed_unasked"] for s in isolated_seen), isolated_seen
