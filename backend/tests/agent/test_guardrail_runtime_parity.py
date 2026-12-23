"""Both runtimes decide a connection call identically from the agent's rules.

For every case the same agent -- the same rules, statuses, basic setting and
connection -- is run through the in-process engine (`run_agent`), the
isolated runtime's `/tool` and its held-call re-run (`_held_call_verdict`),
and the effect, the offer and the usage limit must agree. A personal agent's
closed admin frame holds in all of them and in the tool gateway.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.engine import run_agent
from oc8.data_rights.decide import DataCheck
from oc8.guardrails.model import GuardrailRule, own_action_id, rule_hash
from oc8.modelrouter import CompletionResult, NeutralTool, ToolCall, Usage, chunk_from_result
from oc8.runtime.approval_resume import HeldCall, call_signature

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
        "cc": {"type": "string"},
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
    #: What `mail_get` answers, by `record_id`.
    records: dict[int, dict[str, Any]] = field(default_factory=dict)
    #: The set's own actions.
    own_actions: list[dict[str, Any]] = field(default_factory=list)
    #: `mail_get` answers only after every lookup deadline.
    slow_read: bool = False
    #: The annotations the server lists, by tool.
    annotations: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: The status detail of a rule, by rule id (its tested entities).
    details: dict[str, dict[str, Any]] = field(default_factory=dict)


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
        "plain_outward_with_amount",
        [],
        ("mail_send", {"to": "a@b.de", "amount": 1940}),
        "park",
        offered=True,
    ),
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

#: How a rule reads a mail's amount before a call on it.
CHECK_PATH: dict[str, Any] = {
    "read_tool": "mail_get",
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "response_id": "id",
    "field": "amount",
}
RECORD_RULE = _rule(
    "rv1",
    {"connection": "mail", "tool": "mail_send"},
    "auto",
    conditions=[
        {
            "field": {"source": "record", "check_path": CHECK_PATH},
            "type": "number",
            "op": "gt",
            "value": 2000,
            "then": "approval",
        }
    ],
)
#: The lookup's own read tool held for a person: the agent cannot run it on
#: its own, so the lookup is refused.
READ_HELD = _rule("rg1", {"connection": "mail", "tool": "mail_get"}, "approval")
OWN_MATCH = {"to": "boss@x.de"}
OWN_ACTION = {
    "id": own_action_id("mail", "mail_draft", OWN_MATCH),
    "label": "Entwurf an den Chef",
    "connection": "mail",
    "tool": "mail_draft",
    "match": OWN_MATCH,
}
OWN_AUTO = _rule(
    "oa1",
    {"connection": "mail", "tool": "mail_draft", "own_action": OWN_ACTION["id"]},
    "auto",
)
OWN_APPROVAL = _rule(
    "oa2",
    {"connection": "mail", "tool": "mail_draft", "own_action": OWN_ACTION["id"]},
    "approval",
)
DRAFT_APPROVAL = _rule("ga1", {"connection": "mail", "tool": "mail_draft"}, "approval")
DRAFT_NEVER = _rule("gn1", {"connection": "mail", "tool": "mail_draft"}, "never")
SEND_RECORD = ("mail_send", {"record_id": 1})

CASES += [
    Case(
        "record_under",
        [RECORD_RULE],
        SEND_RECORD,
        "run",
        offered=True,
        records={1: {"id": 1, "amount": 120}},
    ),
    Case(
        "record_over",
        [RECORD_RULE],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1, "amount": 3240}},
    ),
    Case(
        "record_missing",
        [RECORD_RULE],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1}},
    ),
    Case(
        "record_unreadable",
        [RECORD_RULE, READ_HELD],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1, "amount": 120}},
    ),
    Case(
        "record_timeout",
        [RECORD_RULE],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1, "amount": 120}},
        slow_read=True,
    ),
    Case(
        # A closed admin frame that does not let the agent read mail: the
        # lookup is refused, its field is doubt.
        "record_admin_refused",
        [RECORD_RULE],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1, "amount": 120}},
        frame={"closed": True, "tools": {"mail": {**OPEN, "only": ["mail_send"]}}},
    ),
    Case(
        # The lookup's read tool says it is not read-only: never called for
        # a lookup, its field is doubt.
        "record_read_not_readonly",
        [RECORD_RULE],
        SEND_RECORD,
        "park",
        offered=True,
        records={1: {"id": 1, "amount": 120}},
        annotations={"mail_get": {"readOnlyHint": False}},
    ),
    Case(
        "own_action_auto",
        [DRAFT_APPROVAL, OWN_AUTO],
        ("mail_draft", OWN_MATCH),
        "run",
        offered=True,
        own_actions=[OWN_ACTION],
    ),
    Case(
        "own_action_near_miss",
        [DRAFT_APPROVAL, OWN_AUTO],
        ("mail_draft", {"to": "Boss@x.de"}),
        "park",
        offered=True,
        own_actions=[OWN_ACTION],
    ),
    Case(
        # The call is the own action, and its rule holds it: the card names
        # the own action and the value it carries.
        "own_action_approval",
        [OWN_APPROVAL],
        ("mail_draft", {**OWN_MATCH, "amount": 250}),
        "park",
        offered=True,
        basic="selbststaendig",
        own_actions=[OWN_ACTION],
    ),
    Case(
        "own_action_generic_never",
        [DRAFT_NEVER, OWN_AUTO],
        ("mail_draft", OWN_MATCH),
        "deny",
        offered=False,
        own_actions=[OWN_ACTION],
    ),
]

#: A check path whose entity is each call's (`model`), and the rules on it:
#: one that tightens (over 2000 needs approval), one that loosens (up to
#: 5000 runs). Both were tested on `account.move` only.
FROM_CALL_PATH: dict[str, Any] = {
    **CHECK_PATH,
    "from_call": {"record_id": "record_id", "model": "model"},
}
FROM_CALL_TIGHTEN = _rule(
    "ft1",
    {"connection": "mail", "tool": "mail_send"},
    "auto",
    conditions=[
        {
            "field": {"source": "record", "check_path": FROM_CALL_PATH},
            "type": "number",
            "op": "gt",
            "value": 2000,
            "then": "approval",
        }
    ],
)
FROM_CALL_LOOSEN = _rule(
    "fl1",
    {"connection": "mail", "tool": "mail_send"},
    "approval",
    conditions=[
        {
            "field": {"source": "record", "check_path": FROM_CALL_PATH},
            "type": "number",
            "op": "lte",
            "value": 5000,
            "then": "auto",
        }
    ],
)
TESTED_MOVE = {"tested_entities": ["account.move"]}
ON_MOVE = ("mail_send", {"record_id": 1, "model": "account.move"})
ON_PAYSLIP = ("mail_send", {"record_id": 1, "model": "hr.payslip"})
SMALL = {1: {"id": 1, "amount": 120}}

CASES += [
    Case(
        "from_call_tighten_tested",
        [FROM_CALL_TIGHTEN],
        ON_MOVE,
        "run",
        offered=True,
        basic="selbststaendig",
        records=SMALL,
        details={"ft1": TESTED_MOVE},
    ),
    Case(
        # Another entity than the tested one: the field is doubt, so the
        # tightening condition holds.
        "from_call_tighten_untested",
        [FROM_CALL_TIGHTEN],
        ON_PAYSLIP,
        "park",
        offered=True,
        basic="selbststaendig",
        records=SMALL,
        details={"ft1": TESTED_MOVE},
    ),
    Case(
        "from_call_loosen_tested",
        [FROM_CALL_LOOSEN],
        ON_MOVE,
        "run",
        offered=True,
        records=SMALL,
        details={"fl1": TESTED_MOVE},
    ),
    Case(
        # Doubt never loosens: the call stays held.
        "from_call_loosen_untested",
        [FROM_CALL_LOOSEN],
        ON_PAYSLIP,
        "park",
        offered=True,
        records=SMALL,
        details={"fl1": TESTED_MOVE},
    ),
]

#: The capa's declared recipient paths for `mail_send` (`recipient_fields`),
#: merged into the connection's config: the `_declared_recipients` fixture
#: reads them off it, in every runtime, as off a capa's manifest.
MAIL_RECIPIENTS: dict[str, Any] = {"recipient_fields": {"mail_send": ["to", "cc"]}}
#: A learned domain rule: `mail_send` runs on its own when every recipient
#: is at partner.de, under a basic setting that holds every write.
DOMAIN_RULE = _rule(
    "d1",
    {"connection": "mail", "tool": "mail_send", "kind": "outward"},
    None,
    conditions=[
        {
            "field": {"source": "recipients"},
            "type": "text",
            "op": "all_in_domains",
            "value": ["partner.de"],
            "then": "auto",
        }
    ],
    yields_to_conditions=True,
)

CASES += [
    Case(
        "domain_rule_inside",
        [DOMAIN_RULE],
        ("mail_send", {"to": "a@partner.de", "cc": "b@partner.de"}),
        "run",
        offered=True,
        basic="vorsichtig",
        config=MAIL_RECIPIENTS,
    ),
    Case(
        "domain_rule_outside",
        [DOMAIN_RULE],
        ("mail_send", {"to": "a@partner.de", "cc": "b@evil.de"}),
        "park",
        offered=True,
        basic="vorsichtig",
        config=MAIL_RECIPIENTS,
    ),
    Case(
        # A subdomain is another domain: it never loosens.
        "domain_rule_subdomain",
        [DOMAIN_RULE],
        ("mail_send", {"to": "a@mail.partner.de"}),
        "park",
        offered=True,
        basic="vorsichtig",
        config=MAIL_RECIPIENTS,
    ),
    Case(
        "domain_rule_unclear",
        [DOMAIN_RULE],
        ("mail_send", {"to": "a+x@partner.de"}),
        "park",
        offered=True,
        basic="vorsichtig",
        config=MAIL_RECIPIENTS,
    ),
    Case(
        # No declared recipient paths: the read is never trusted, so the rule
        # never loosens and the card keeps no recipients to learn from.
        "domain_rule_undeclared",
        [DOMAIN_RULE],
        ("mail_send", {"to": "a@partner.de"}),
        "park",
        offered=True,
        basic="vorsichtig",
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

#: A closed personal frame without `mail_draft`, and the agent's own action
#: `auto` for it: the admin floor wins.
PERSONAL_OWN_ACTION = Case(
    "personal_own_action",
    [OWN_AUTO],
    ("mail_draft", OWN_MATCH),
    "deny",
    offered=False,
    frame={"closed": True, "tools": {"mail": {**OPEN, "only": ["mail_get"]}}},
    own_actions=[OWN_ACTION],
)


# --------------------------------------------------------------------- seeding


async def _seed(db: Any, tenant: uuid.UUID, case: Case) -> tuple[m.Agent, m.McpConnection]:
    # A closed frame is what makes a personal department's limits the admin
    # floor (`oc8.guardrails.runtime`); the department's kind adds nothing.
    personal = case.frame.get("closed") is True
    # The record the case's lookups read, in every runtime.
    _Server.records = case.records
    _Server.slow = case.slow_read
    _Server.annotations = case.annotations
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
        guardrails={
            "schema_version": 1,
            "basic": case.basic,
            "rules": case.rules,
            **({"own_actions": case.own_actions} if case.own_actions else {}),
        },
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
                detail=case.details.get(raw["id"], {}),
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
    return [
        NeutralTool(
            name=n, description=n, parameters=SCHEMA, annotations=_Server.annotations.get(n)
        )
        for n in TOOLS
    ]


def _notes(name: str) -> dict[str, Any]:
    notes = _Server.annotations.get(name)
    return {"annotations": notes} if notes is not None else {}


def _listing() -> list[dict[str, Any]]:
    return [{"name": n, "description": n, "inputSchema": SCHEMA, **_notes(n)} for n in TOOLS]


class _Server:
    """The connection's tool server, shared by every path."""

    calls: list[str] = []
    records: dict[int, dict[str, Any]] = {}
    slow: bool = False
    annotations: dict[str, dict[str, Any]] = {}

    def __init__(self, *_a: Any, **_kw: Any) -> None:
        self.tools = _neutral()

    async def __aenter__(self) -> _Server:
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        return False

    @classmethod
    async def answer(cls, name: str, arguments: dict[str, Any]) -> str:
        cls.calls.append(name)
        if name == "mail_get":
            if cls.slow:
                await asyncio.sleep(30)
            return json.dumps(cls.records.get(int(arguments["record_id"]), {}))
        return f"{name} ok"

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        return await type(self).answer(name, arguments)


@pytest.fixture(autouse=True)
def _tool_server(monkeypatch: pytest.MonkeyPatch) -> None:
    _Server.calls = []
    _Server.records = {}
    _Server.slow = False
    _Server.annotations = {}
    # A slow read is late after a fraction of a second here, not after 4 s.
    monkeypatch.setattr("oc8.guardrails.lookup.LOOKUP_TIMEOUT_S", 0.2)
    monkeypatch.setattr("oc8.guardrails.lookup.LOOKUP_BUDGET_S", 0.4)

    async def _pool_call(
        _cid: uuid.UUID, *, tool: str, arguments: dict[str, Any], **_kw: Any
    ) -> str:
        return await _Server.answer(tool, arguments)

    async def _pool_tools(_cid: uuid.UUID, **_kw: Any) -> list[NeutralTool]:
        return _neutral()

    monkeypatch.setattr("oc8.agent.mcp_client.McpSession", _Server)
    monkeypatch.setattr("oc8.agent.mcp_pool.call", _pool_call)
    monkeypatch.setattr("oc8.agent.mcp_pool.tools", _pool_tools)


@pytest.fixture(autouse=True)
def _declared_recipients(monkeypatch: pytest.MonkeyPatch) -> None:
    """A case's declared recipient paths come off its connection's config
    (`MAIL_RECIPIENTS`), as a capa's come off its manifest, at every site
    that reads them: the connection here is no capa's."""
    from oc8.guardrails.recipients import recipient_fields_spec

    def _declared(config: Any) -> dict[str, tuple[str, ...]] | None:
        return recipient_fields_spec(config if isinstance(config, dict) else None)

    for target in (
        "oc8.agent.mcp_auth.declared_recipient_fields",
        "oc8.agent.engine._declared_recipient_fields",
        "oc8.api.v1.internal_agent._declared_recipient_fields",
        "oc8.api.mcp_gateway._declared_recipient_fields",
        "oc8.guardrails.lookup.declared_recipient_fields",
    ):
        monkeypatch.setattr(target, _declared)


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
    *,
    routed: bool = False,
) -> tuple[str, bool]:
    """`routed`: the run also reaches a second connection offering the same
    tools, so every tool is advertised qualified (`RoutedToolset`)."""
    name, arguments = case.call
    shown = f"mail__{name}" if routed else name
    model = _Model(
        [_turn(ToolCall(id=f"c{i}", name=shown, arguments=arguments)) for i in range(case.times)]
        + [_turn()]
    )
    monkeypatch.setattr("oc8.agent.engine.stream_completion_with_fallback", model)
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, conn = await _seed(db, tenant, case)
        conns = [conn]
        if routed:
            twin = m.McpConnection(
                tenant_id=tenant,
                department_id=conn.department_id,
                name="mail2",
                transport="stdio",
                server_url="stdio://mail2",
                connected=True,
                config=dict(conn.config),
                scopes=SCOPES,
            )
            db.add(twin)
            dept = await db.get(m.Department, conn.department_id)
            assert dept is not None
            tools = dict(case.frame.get("tools") or {})
            dept.frame = {**case.frame, "tools": {**tools, "mail2": tools.get("mail", OPEN)}}
            await db.flush()
            conns.append(twin)
        result = await run_agent(
            db, agent=agent, task_text="go", tenant_id=tenant, mcp_conn=conn, mcp_conns=conns
        )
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
    return effect, shown in model.offered[0]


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
    db: Any, tenant: uuid.UUID, case: Case, **context: Any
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
            **NOBODY_ASKED,
            "task": "x",
            "mcp_connection_id": str(conn.id),
            "tool_file_arguments": {},
            "tool_file_connections": ["mail"],
            "tool_schemas": _listing(),
            "tool_gate_specs": {n: {"inputSchema": SCHEMA, **_notes(n)} for n in TOOLS},
            **context,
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
        held_ctx = {**run_row.context, "consumed_tool_approvals": []}
        # Tiered, valued and looked up as `_finish_elicitation` does before
        # the re-run.
        guard = internal_agent._held_guard(conn_row, held_ctx, name, name, arguments, [])
        record_values = await internal_agent._record_values(
            db,
            run=run_row,
            agent=loaded_agent,
            conn=conn_row,
            ctx=held_ctx,
            tool=name,
            arguments=arguments,
            tier=guard.tier,
            value_spec=guard.value_spec,
            guardrails=guardrails,
            data_check=DataCheck(),
        )
        held, why, _on_approval, _card = internal_agent._held_call_verdict(
            agent=loaded_agent,
            dept=dept,
            conn=conn_row,
            pinned=pinned,
            ctx=held_ctx,
            tool=name,
            advertised=name,
            arguments=arguments,
            active_skills=[],
            guardrails=guardrails,
            guard=guard,
            held_call=HeldCall(call_signature(name, arguments), str(conn_row.id), alone=True),
            record_values=record_values,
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
    erlauben" is offered (or not) alike: only a plain write hold offers it
    (never a hold by a record field, a value or an outward call)."""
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

    gateway_cards: list[dict[str, Any]] = []
    await _gateway(app_session, case, cards=gateway_cards)
    (gateway_card,) = gateway_cards

    assert terms(engine_card) == terms(isolated_card) == terms(gateway_card)
    # A write the generic tool's rule holds (a near-miss own action is
    # one) offers it like a write the basic setting holds.
    assert terms(engine_card)[3] is (case.id in {"vorsichtig_write", "own_action_near_miss"})


def _learn(payload: dict[str, Any]) -> tuple[Any, ...]:
    """What a held card stores for learning from its decision."""
    g = payload.get("guardrail") or {}
    return (
        payload.get("risk_tier"),
        "connection_id" in payload,
        g.get("source"),
        g.get("compared"),
        g.get("own_actions"),
        g.get("recipients"),
    )


#: What each parked case's cards store as the compared value.
COMPARED: dict[str, Any] = {
    "value_over": {"field": {"source": "capa", "key": "value_eur"}, "value": 6000.0},
    "plain_outward_with_amount": {
        "field": {"source": "capa", "key": "value_eur"},
        "value": 1940.0,
    },
    "record_over": {"field": {"source": "record", "check_path": CHECK_PATH}, "value": 3240.0},
    "own_action_approval": {"field": {"source": "capa", "key": "value_eur"}, "value": 250.0},
}
#: What each parked case's cards name as the own actions the call is.
OWN_ACTIONS: dict[str, Any] = {"own_action_approval": [OWN_ACTION["id"]]}
#: What each parked case's cards keep of its recipients: only on a tool with
#: declared recipient paths, so none of the undeclared mail cases.
RECIPIENTS: dict[str, Any] = {
    "domain_rule_outside": {"domains": ["evil.de", "partner.de"]},
    "domain_rule_subdomain": {"domains": ["mail.partner.de"]},
    "domain_rule_unclear": {"unclear": True},
}


@pytest.mark.parametrize("case", _PARKED, ids=[c.id for c in _PARKED])
async def test_cards_store_the_learning_terms_alike(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    """The engine, `/tool` and the gateway store the same compared value,
    own actions, tier and connection on a held call's card."""
    engine_cards: list[dict[str, Any]] = []
    isolated_cards: list[dict[str, Any]] = []
    gateway_cards: list[dict[str, Any]] = []
    await _engine(app_session, monkeypatch, case, engine_cards)
    await _isolated(app_session, case, isolated_cards)
    await _gateway(app_session, case, cards=gateway_cards)
    (engine_card,) = engine_cards
    (isolated_card,) = isolated_cards
    (gateway_card,) = gateway_cards
    assert _learn(engine_card) == _learn(isolated_card) == _learn(gateway_card)
    assert _learn(engine_card)[3] == COMPARED.get(case.id)
    assert _learn(engine_card)[4] == OWN_ACTIONS.get(case.id)
    assert _learn(engine_card)[-1] == RECIPIENTS.get(case.id)
    assert _learn(engine_card)[1] is True


async def _held_rerun_card(
    app_session: AppSessionFactory, case: Case, **context: Any
) -> tuple[tuple[str, str] | None, list[dict[str, Any]]]:
    """Re-run `case`'s call after an answered elicitation
    (`_finish_elicitation`): what it returned and the cards it raised.
    `context`: merged into the run's context."""
    from oc8.api.v1 import internal_agent

    name, arguments = case.call
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        _agent, _conn, run = await _isolated_run(db, tenant, case)
        run.context = {
            **run.context,
            "pending_elicitation": {
                "connection": "mail",
                "tool": name,
                "advertised": name,
                "arguments": arguments,
                "question": "?",
                "merged": True,
            },
            "clarifications": [{"question": "?", "answer": "ja"}],
            **context,
        }
        await db.flush()
        loaded_agent, dept, _conn_row, pinned = await internal_agent._load(db, run)
        parked = await internal_agent._finish_elicitation(
            db,
            run,
            dept,
            dict(run.context),
            [],
            agent=loaded_agent,
            pinned=pinned,
            active_skills=[],
        )
    return parked, await _cards(app_session, tenant)


_RERUN = [
    c
    for c in CASES
    if c.id
    in {"record_over", "plain_outward_with_amount", "own_action_approval", "domain_rule_outside"}
]


@pytest.mark.parametrize("case", _RERUN, ids=[c.id for c in _RERUN])
async def test_the_held_rerun_card_stores_the_learning_terms(
    app_session: AppSessionFactory, case: Case
) -> None:
    parked, cards = await _held_rerun_card(app_session, case)
    assert parked is not None and parked[0] == "waiting_for_approval"
    (card,) = cards
    isolated_cards: list[dict[str, Any]] = []
    await _isolated(app_session, case, isolated_cards)
    (isolated_card,) = isolated_cards
    assert _learn(card) == _learn(isolated_card)
    assert _learn(card)[3] == COMPARED.get(case.id)
    assert _learn(card)[4] == OWN_ACTIONS.get(case.id)
    assert _learn(card)[-1] == RECIPIENTS.get(case.id)
    assert card["guardrail"]["connection"] == "mail" and card["guardrail"]["tool"] == case.call[0]


async def test_a_rerun_that_loses_its_approval_to_a_race_keeps_the_card_terms(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answered call was approved, but a racing request used the
    approval first (`claim_approval` finds none left): the call parks again,
    and its card stores the same terms as a card the verdict parked."""
    from oc8.api.v1 import internal_agent

    async def _gone(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(internal_agent, "claim_approval", _gone)
    case = next(c for c in CASES if c.id == "plain_outward_with_amount")
    name, arguments = case.call
    parked, cards = await _held_rerun_card(
        app_session, case, resolved_tool_approvals=[_approval(name, arguments)]
    )
    assert parked is not None and parked[0] == "waiting_for_approval"
    (card,) = cards
    assert card["risk_tier"] == "outward" and card["connection_id"]
    assert card["guardrail"]["source"] == "basic"
    assert _learn(card)[3] == COMPARED[case.id]
    monkeypatch.undo()
    isolated_cards: list[dict[str, Any]] = []
    await _isolated(app_session, case, isolated_cards)
    (isolated_card,) = isolated_cards
    assert _learn(card) == _learn(isolated_card)


async def test_a_held_core_tool_card_names_no_connection_in_the_gateway(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A core tool held at the gateway stores `connection_id: None`, as the
    engine stores it (`engine._card_connection(core=True)`), even when the
    run has exactly one connection: no agent rule can name a core tool.

    Today the gateway answers every core tool in its own branches (or its
    backstop) before a call can be held, so the test lets one through to the
    generic path and holds it there, pinning the card it would store."""
    from oc8.agent.control_tools import CONTROL_TOOL_NAMES
    from oc8.agent.engine import _card_connection
    from oc8.authz.pdp import Decision, Effect

    def _held(*_a: Any, **_kw: Any) -> Decision:
        return Decision(Effect.REQUIRE_APPROVAL, "needs approval")

    monkeypatch.setattr("oc8.api.mcp_gateway._authorize", _held)
    monkeypatch.setattr(
        "oc8.api.mcp_gateway.CONTROL_TOOL_NAMES", CONTROL_TOOL_NAMES - {"todo_write"}
    )
    case = Case("core_held", [], ("todo_write", {"text": "x"}), "park", offered=True)
    cards: list[dict[str, Any]] = []
    assert await _gateway(app_session, case, cards=cards) == "park"
    (card,) = cards
    assert "connection_id" in card and card["connection_id"] is None
    assert {"connection_id": card["connection_id"]} == _card_connection(None, core=True)
    assert "guardrail" not in card


@pytest.mark.parametrize("case_id", ["record_over", "domain_rule_outside"])
async def test_the_card_carries_only_the_one_compared_value(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case_id: str
) -> None:
    """D1: the card's guardrail terms hold the compared value and the
    recipients' domains only, never another argument, an address or the
    looked-up record."""
    case = next(c for c in CASES if c.id == case_id)
    cards: list[dict[str, Any]] = []
    await _engine(app_session, monkeypatch, case, cards)
    await _isolated(app_session, case, cards)
    await _gateway(app_session, case, cards=cards)
    _parked, rerun = await _held_rerun_card(app_session, case)
    cards += rerun
    assert len(cards) == 4
    for card in cards:
        assert set(card["guardrail"]) <= {
            "source",
            "rule_id",
            "state",
            "connection",
            "tool",
            "compared",
            "own_actions",
            "recipients",
        }, card["guardrail"]
        if "compared" in card["guardrail"]:
            assert set(card["guardrail"]["compared"]) == {"field", "value"}
        if "recipients" in card["guardrail"]:
            assert set(card["guardrail"]["recipients"]) <= {"domains", "unclear"}
            assert "@" not in json.dumps(card["guardrail"])
    assert any("compared" in c["guardrail"] or "recipients" in c["guardrail"] for c in cards)


async def _gateway(
    app_session: AppSessionFactory,
    case: Case,
    *,
    cards: list[dict[str, Any]] | None = None,
    **context: Any,
) -> str:
    """The tool gateway's effect on the call: run, park or deny."""
    name, arguments = case.call
    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn, run = await _isolated_run(db, tenant, case, **context)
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
    if cards is not None:
        cards += await _cards(app_session, tenant)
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
        "plain_outward_with_amount",
        "selbststaendig_outward",
        "selbststaendig_destructive",
        "record_under",
        "record_over",
        "record_read_not_readonly",
        "own_action_auto",
        "own_action_approval",
        "own_action_generic_never",
        "from_call_tighten_tested",
        "from_call_tighten_untested",
        "from_call_loosen_tested",
        "from_call_loosen_untested",
        "domain_rule_inside",
        "domain_rule_outside",
        "domain_rule_subdomain",
        "domain_rule_unclear",
        "domain_rule_undeclared",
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


async def test_personal_admin_floor_beats_an_own_action_everywhere(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed personal frame without the tool, and the agent's own action
    `auto` for it: denied in the engine, `/tool`, the held re-run and the
    gateway."""
    case = PERSONAL_OWN_ACTION
    engine_effect, engine_offered = await _engine(app_session, monkeypatch, case)
    tool_effect, held_effect, isolated_offered = await _isolated(app_session, case)
    assert engine_effect == tool_effect == held_effect == "deny"
    assert not engine_offered and not isolated_offered
    assert await _gateway(app_session, case) == "deny"


async def test_lookup_runs_before_the_call_in_every_runtime(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record is read once, before the call is decided, through the
    agent's own session; a call it holds is never sent."""
    case = next(c for c in CASES if c.id == "record_over")
    assert (await _engine(app_session, monkeypatch, case))[0] == "park"
    assert _Server.calls == ["mail_get"]
    assert (await _isolated(app_session, case))[0] == "park"
    # `/tool` read it once; the held re-run below read it again.
    assert _Server.calls == ["mail_get", "mail_get"]
    assert await _gateway(app_session, case) == "park"
    assert _Server.calls == ["mail_get"]


async def test_an_untested_entity_is_not_read_in_any_runtime(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call on an entity the rule was not tested on costs no read: its
    record field is doubt, unread, in the engine, `/tool`, the held re-run
    and the gateway."""
    case = next(c for c in CASES if c.id == "from_call_loosen_untested")
    assert (await _engine(app_session, monkeypatch, case))[0] == "park"
    assert "mail_get" not in _Server.calls
    assert (await _isolated(app_session, case))[0] == "park"
    assert "mail_get" not in _Server.calls
    assert await _gateway(app_session, case) == "park"
    assert "mail_get" not in _Server.calls


async def test_no_lookup_without_a_record_rule(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call no rule in effect reads a record for costs no read."""
    case = next(c for c in CASES if c.id == "value_under")
    assert (await _engine(app_session, monkeypatch, case))[0] == "run"
    assert _Server.calls == ["mail_send"]
    assert await _gateway(app_session, case) == "run"
    assert _Server.calls == ["mail_send"]


#: Each record case's lookup outcome, and the value the audit keeps.
LOOKUP_OUTCOMES: dict[str, tuple[str, Any]] = {
    "record_under": ("ok", 120),
    "record_over": ("ok", 3240),
    "record_missing": ("missing", None),
    "record_unreadable": ("refused", None),
    "record_read_not_readonly": ("refused", None),
    "record_timeout": ("timeout", None),
    "record_admin_refused": ("refused", None),
}
_RECORD_CASES = [c for c in CASES if c.id in LOOKUP_OUTCOMES]


@pytest.mark.parametrize("case", _RECORD_CASES, ids=[c.id for c in _RECORD_CASES])
async def test_every_runtime_looks_up_alike_and_audits_the_compared_value_only(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    """The same lookup outcome in the engine, `/tool`, the held re-run and the
    gateway, audited once per call: the compared value only on success,
    never the response."""
    from oc8.guardrails.lookup import LOOKUP_EVENT

    tenants: list[uuid.UUID] = []
    real_seed = _seed

    async def _spy(db: Any, tenant: uuid.UUID, c: Case) -> Any:
        tenants.append(tenant)
        return await real_seed(db, tenant, c)

    monkeypatch.setattr(f"{__name__}._seed", _spy)
    await _engine(app_session, monkeypatch, case)
    await _isolated(app_session, case)
    assert await _gateway(app_session, case) == case.effect
    status, value = LOOKUP_OUTCOMES[case.id]
    # The engine; `/tool` and the held re-run; the gateway.
    expected_calls = [1, 2, 1]
    assert len(tenants) == len(expected_calls)
    for tenant, calls in zip(tenants, expected_calls, strict=True):
        async with app_session(tenant) as db:
            rows = (
                (
                    await db.execute(
                        select(m.AuditEvent).where(
                            m.AuditEvent.tenant_id == tenant, m.AuditEvent.action == LOOKUP_EVENT
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == calls, rows
        for row in rows:
            resource = row.resource
            assert resource["status"] == status, resource
            assert resource["read_tool"] == "mail_get" and resource["rule_ids"] == ["rv1"]
            assert resource.get("value") == value
            assert set(resource) <= {
                "agent_id",
                "run_id",
                "connection",
                "tool",
                "read_tool",
                "record_id",
                "rule_ids",
                "status",
                "duration_ms",
                "value",
            }


_ROUTED = [c for c in CASES if c.id in {"record_under", "record_over", "record_read_not_readonly"}]


@pytest.mark.parametrize("case", _ROUTED, ids=[c.id for c in _ROUTED])
async def test_routed_engine_run_looks_up_alike(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, case: Case
) -> None:
    """An engine run over several connections advertises every tool
    qualified (`RoutedToolset`) and decides the lookup as a single-connection
    run does: a read tool annotated as not read-only is refused, its field
    is doubt and the call is held."""
    effect, offered = await _engine(app_session, monkeypatch, case, routed=True)
    assert (effect, offered) == (case.effect, case.offered)
    read = ["mail_get"] if case.id != "record_read_not_readonly" else []
    assert _Server.calls[: len(read)] == read and _Server.calls.count("mail_get") == len(read)


async def test_no_lookup_for_a_call_the_mode_withholds(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/plan withholds every write whatever its record says: the call is
    refused without reading the record, in the engine, `/tool`, the held
    re-run and the gateway."""
    from oc8.api.v1 import internal_agent
    from oc8.chat.modes import PLAN

    case = next(c for c in CASES if c.id == "record_under")
    name, arguments = case.call
    monkeypatch.setattr("oc8.agent.engine.mode_from_context", lambda _ctx: PLAN)
    assert (await _engine(app_session, monkeypatch, case))[0] == "deny"
    assert _Server.calls == []

    _Server.calls = []
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        agent, _conn, run = await _isolated_run(db, tenant, case, chat_mode="plan")
        agent_id, run_id = agent.id, run.id
    code, body = await _post(
        _agent_token(tenant, agent_id, run_id),
        f"/api/v1/internal/agent/{run_id}/tool",
        {"id": "c0", "name": name, "arguments": arguments},
    )
    assert code == 200, body
    assert "/plan changes nothing" in body["output"], body
    assert _Server.calls == []

    async with app_session(tenant) as db:
        run_row = await db.get(m.AgentRun, run_id)
        assert run_row is not None
        loaded_agent, dept, conn_row, pinned = await internal_agent._load(db, run_row)
        assert conn_row is not None
        guardrails = await internal_agent._guardrails(
            db, agent=loaded_agent, pinned=pinned, dept=dept
        )
        guard = internal_agent._held_guard(
            conn_row, dict(run_row.context), name, name, arguments, []
        )
        values = await internal_agent._record_values(
            db,
            run=run_row,
            agent=loaded_agent,
            conn=conn_row,
            ctx=dict(run_row.context),
            tool=name,
            arguments=arguments,
            tier=guard.tier,
            value_spec=guard.value_spec,
            guardrails=guardrails,
            data_check=DataCheck(),
        )
    assert values == {} and _Server.calls == []

    assert await _gateway(app_session, case, chat_mode="plan") == "deny"
    assert _Server.calls == []


async def test_held_rerun_reads_the_record(app_session: AppSessionFactory) -> None:
    """An answered elicitation re-runs the call through `_finish_elicitation`:
    it reads the record first and is decided with its value."""
    from oc8.api.v1 import internal_agent

    case = next(c for c in CASES if c.id == "record_under")
    name, arguments = case.call
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        _agent, _conn, run = await _isolated_run(db, tenant, case)
        run.context = {
            **run.context,
            "pending_elicitation": {
                "connection": "mail",
                "tool": name,
                "advertised": name,
                "arguments": arguments,
                "question": "?",
                "merged": True,
            },
            "clarifications": [{"question": "?", "answer": "ja"}],
        }
        await db.flush()
        _Server.calls = []
        loaded_agent, dept, _conn_row, pinned = await internal_agent._load(db, run)
        ctx = dict(run.context)
        parked = await internal_agent._finish_elicitation(
            db,
            run,
            dept,
            ctx,
            [],
            agent=loaded_agent,
            pinned=pinned,
            active_skills=[],
        )
    assert parked is None
    assert _Server.calls == ["mail_get", name]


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
