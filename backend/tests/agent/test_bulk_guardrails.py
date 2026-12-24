"""Guardrails on a single-record tool hold for its bulk tool, and the ones on
the delete tool for a delete inside a write's values.

Every case runs on the real Odoo capa's declarations (`bulk_tools`,
`linked_deletes`, its attributes and scopes) through the in-process engine,
the isolated runtime's `/tool` and its held re-run, and the tool gateway, and
they must agree.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.agent import test_guardrail_runtime_parity as parity
from tests.agent.test_guardrail_runtime_parity import OPEN, Case, _rule
from tests.conftest import AppSessionFactory
from tests.data_rights.rights import NOBODY_ASKED

from oc8 import models as m
from oc8.agent.blast_radius import LIMITS_KEY, RECORDS_PER_RUN
from oc8.capas.discovery import resolve_tool_pack_connection
from oc8.config import get_settings
from oc8.modelrouter import NeutralTool

pytestmark = pytest.mark.asyncio

_CAPAS = Path(__file__).resolve().parents[3] / "capas"
_CONTRACT = _CAPAS / "odoo_mcp/tests/fixtures/bridge_contract/tools_list.json"
_LISTED = json.loads(_CONTRACT.read_text())
LISTED: list[dict[str, Any]] = _LISTED if isinstance(_LISTED, list) else _LISTED["tools"]
CHANGES = ["create_record", "update_record", "delete_record", "post_message"]

#: Agents from before rules: (the agent's old narrowing, its department's frame).
_OLD: dict[str, dict[str, Any]] = {}
#: The tenants a test seeded, one per runtime and call.
_TENANTS: list[uuid.UUID] = []

_tool_server = parity._tool_server
_declared_recipients = parity._declared_recipients


@pytest.fixture(autouse=True)
def _odoo(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """The connection the parity helpers seed is the Odoo capa's, with the
    tools the bridge lists."""
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_CAPAS))
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    declared = resolve_tool_pack_connection("odoo_mcp", "primary")
    assert declared is not None and isinstance(declared.scopes, dict)
    config = {
        **{k: v for k, v in declared.config.items() if k not in ("env", "secret_env")},
        "command": "x",
        "args": [],
        "read_before_write": False,
        "_plugin_name": "odoo_mcp",
        "_connection_key": "primary",
    }

    def _tools() -> list[NeutralTool]:
        return [
            NeutralTool(
                name=t["name"],
                description=t["name"],
                parameters=t["inputSchema"],
                annotations=t.get("annotations"),
            )
            for t in LISTED
        ]

    def _listing() -> list[dict[str, Any]]:
        return [{**t, "description": t["name"]} for t in LISTED]

    run_of, seed_of = parity._isolated_run, parity._seed

    async def _run(db: Any, tenant: uuid.UUID, case: Case, **context: Any) -> Any:
        specs = {
            t["name"]: {"inputSchema": t["inputSchema"], "annotations": t.get("annotations")}
            for t in LISTED
        }
        return await run_of(db, tenant, case, **{"tool_gate_specs": specs, **context})

    async def _seed(db: Any, tenant: uuid.UUID, case: Case) -> Any:
        agent, conn = await seed_of(db, tenant, case)
        _TENANTS.append(tenant)
        parity._Server.annotations = {}
        if case.id in _OLD:
            agent.guardrails = {}
            agent.narrowing = _OLD[case.id]
            await db.flush()
        return agent, conn

    class _Model(parity._Model):
        """Asked once more after a change (the check that it worked): done."""

        def __call__(self, *a: Any, **kw: Any) -> Any:
            self.script = self.script or [parity._turn()]
            return super().__call__(*a, **kw)

    async def _answer(name: str, arguments: dict[str, Any]) -> str:
        parity._Server.calls.append(name)
        if name == "get_record":
            record = parity._Server.records.get(int(arguments["record_id"]))
            return json.dumps({"record": record})
        return f"{name} ok"

    _TENANTS.clear()
    monkeypatch.setattr(parity, "CONFIG", config)
    monkeypatch.setattr(parity, "_Model", _Model)
    monkeypatch.setattr(parity, "SCOPES", declared.scopes)
    monkeypatch.setattr(parity, "TOOLS", [t["name"] for t in LISTED])
    monkeypatch.setattr(parity, "_neutral", _tools)
    monkeypatch.setattr(parity, "_listing", _listing)
    monkeypatch.setattr(parity, "_isolated_run", _run)
    monkeypatch.setattr(parity, "_seed", _seed)
    monkeypatch.setattr(parity._Server, "answer", staticmethod(_answer))


async def _effects(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
    cards: list[dict[str, Any]] | None = None,
) -> tuple[str, str, str, str]:
    """(engine, /tool, held re-run, gateway)."""
    engine, engine_offered = await parity._engine(app_session, monkeypatch, case, cards)
    tool, held, isolated_offered = await parity._isolated(app_session, case, cards)
    gateway = await parity._gateway(app_session, case, cards=cards)
    assert engine_offered == isolated_offered == case.offered
    return engine, tool, held, gateway


async def _all(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    case: Case,
    cards: list[dict[str, Any]] | None = None,
) -> None:
    assert await _effects(app_session, monkeypatch, case, cards) == (case.effect,) * 4


async def _rows(app_session: AppSessionFactory, column: Any) -> list[list[Any]]:
    """One column (or row), per tenant the test seeded."""
    out: list[list[Any]] = []
    for tenant in _TENANTS:
        async with app_session(tenant) as db:
            out.append(list((await db.execute(select(column))).scalars().all()))
    return out


def _on(tool: str, state: str | None, **extra: Any) -> dict[str, Any]:
    return _rule("r1", {"connection": "mail", "tool": tool}, state, **extra)


def _value(op: str, value: float, then: str) -> dict[str, Any]:
    return {
        "field": {"source": "capa", "key": "value_eur"},
        "type": "number",
        "op": op,
        "value": value,
        "then": then,
    }


def _model(value: str, then: str) -> dict[str, Any]:
    return {
        "field": {"source": "capa", "key": "model"},
        "type": "text",
        "op": "eq",
        "value": value,
        "then": then,
    }


def _order(amount: float) -> dict[str, Any]:
    line = {"product_id": 1, "price_unit": amount / 2, "product_uom_qty": 2}
    return {"partner_id": 1, "order_line": [[0, 0, line]]}


def _orders(*amounts: float) -> tuple[str, dict[str, Any]]:
    return "create_records", {"model": "sale.order", "records": [_order(a) for a in amounts]}


LEADS = ("create_records", {"model": "crm.lead", "records": [{"name": "A"}, {"name": "B"}]})
BY_IDS = (
    "update_records",
    {"model": "crm.lead", "record_ids": [1, 2, 2], "values": {"priority": "1"}},
)
EACH = (
    "update_records",
    {
        "model": "crm.lead",
        "updates": [{"id": 1, "values": {"priority": "1"}}, {"id": 2, "values": {"color": 3}}],
    },
)


async def test_approval_on_create_record_covers_create_records(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    cards: list[dict[str, Any]] = []
    case = Case("a", [_on("create_record", "approval")], LEADS, "park", offered=True)
    await _all(app_session, monkeypatch, case, cards)
    assert {c["guardrail"]["tool"] for c in cards} == {"create_records"}
    # Allowing `create_records` for good would not lift a rule on `create_record`.
    from oc8.guardrails.card_rule import rule_offered

    for payload in cards:
        assert not rule_offered(
            m.ApprovalRequest(
                tenant_id=uuid.uuid4(),
                agent_id=uuid.uuid4(),
                action_type="tool_send",
                payload=payload,
            )
        )


@pytest.mark.parametrize("call", [BY_IDS, EACH])
async def test_deny_on_update_record_covers_update_records(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    await _all(
        app_session,
        monkeypatch,
        Case("d", [_on("update_record", "never")], call, "deny", offered=False),
    )


@pytest.mark.parametrize(("model", "effect"), [("helpdesk.ticket", "deny"), ("crm.lead", "run")])
async def test_model_condition_covers_bulk(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, model: str, effect: str
) -> None:
    rule = _on("create_record", "auto", conditions=[_model("helpdesk.ticket", "never")])
    call = ("create_records", {"model": model, "records": [{"name": "A"}]})
    await _all(app_session, monkeypatch, Case("m", [rule], call, effect, offered=True))


@pytest.mark.parametrize(
    ("amounts", "effect"),
    [((400, 400, 400), "park"), ((300, 300, 300), "run"), ((1200,), "park")],
)
async def test_value_limit_uses_the_sum_over_records(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    amounts: tuple[float, ...],
    effect: str,
) -> None:
    rule = _on("create_record", "auto", conditions=[_value("gte", 1000, "approval")])
    cards: list[dict[str, Any]] = []
    case = Case("v", [rule], _orders(*amounts), effect, offered=True)
    await _all(app_session, monkeypatch, case, cards)
    if effect == "park":
        assert {c["guardrail"]["compared"]["value"] for c in cards} == {1200.0}


async def test_a_value_that_loosens_must_hold_for_the_sum(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = _on("create_record", "approval", conditions=[_value("lt", 1000, "auto")])
    case = Case("l", [rule], _orders(400, 400, 400), "park", offered=True)
    await _all(app_session, monkeypatch, case)


async def test_one_value_for_many_ids_counts_once_per_id(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = _on("update_record", "auto", conditions=[_value("gte", 1000, "approval")])
    values = {"expected_revenue": 400}
    for ids, effect in (([1, 2, 3], "park"), ([1, 2, 2], "run")):
        call = ("update_records", {"model": "crm.lead", "record_ids": ids, "values": values})
        await _all(app_session, monkeypatch, Case("i", [rule], call, effect, offered=True))


async def test_only_list_with_the_single_tool_still_refuses_bulk(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    only = {**OPEN, "only": ["get_record", "create_record"]}
    _OLD["only"] = {"tools": {"mail": only}}
    await _all(app_session, monkeypatch, Case("only", [], LEADS, "deny", offered=False))
    single = ("create_record", {"model": "crm.lead", "values": {"name": "A"}})
    await _all(app_session, monkeypatch, Case("only", [], single, "run", offered=True))


@pytest.mark.parametrize("level", ["agent", "department", "personal"])
async def test_rules_saved_in_the_old_form_cover_bulk(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    """`approval_actions`, a value threshold and a usage limit as an agent, a
    department or a personal department's closed frame stored them."""
    policies = {
        "park": {**OPEN, "approval_actions": ["create_record"]},
        "deny": {**OPEN, "limits": [{"tools": ["create_record"], "max": 2, "per": "day"}]},
    }
    over = {**OPEN, "approval_eur": 1000}
    for policy, call, effect in (
        (policies["park"], LEADS, "park"),
        (over, _orders(400, 400, 400), "park"),
        (over, _orders(300, 300, 300), "run"),
        (policies["deny"], _orders(1, 1, 1), "deny"),
    ):
        name = f"old-{level}"
        _OLD[name] = {"tools": {"mail": policy}} if level == "agent" else {}
        frame: dict[str, Any] = {"tools": {"mail": OPEN if level == "agent" else policy}}
        if level == "personal":
            frame["closed"] = True
        case = Case(name, [], call, effect, offered=True, frame=frame)
        engine, tool, held, gateway = await _effects(app_session, monkeypatch, case)
        assert (engine, tool, gateway) == (effect,) * 3, policy
        # The verdict alone: usage is counted where the held call is sent.
        assert held == ("run" if effect == "deny" else effect)


async def test_a_usage_limit_counts_every_record(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = {"max": 3, "per": "day"}
    rule = _on("create_record", None, limit=limit)
    fits = Case("u", [rule], LEADS, "run", offered=True)
    assert (await _effects(app_session, monkeypatch, fits)) == ("run",) * 4
    assert await _rows(app_session, m.ToolUsageCounter.count) == [[2]] * 3
    four = ("create_records", {"model": "crm.lead", "records": [{"name": str(i)} for i in "abcd"]})
    engine, tool, _held, gateway = await _effects(
        app_session, monkeypatch, Case("u", [rule], four, "deny", offered=True)
    )
    assert (engine, tool, gateway) == ("deny",) * 3


def _count_in_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run_agent = parity.run_agent

    async def _with_a_run(db: Any, **kw: Any) -> Any:
        """The ceiling is per run: the engine counts only when it has one."""
        run = m.AgentRun(
            tenant_id=kw["tenant_id"],
            agent_id=kw["agent"].id,
            state="running",
            context=dict(NOBODY_ASKED),
        )
        db.add(run)
        await db.flush()
        return await real_run_agent(db, run_id=run.id, **kw)

    monkeypatch.setattr(parity, "run_agent", _with_a_run)


@pytest.mark.parametrize("tool", ["update_records", "create_records"])
async def test_every_bulk_record_counts_towards_the_blast_radius(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    _count_in_a_run(monkeypatch)
    frame = {"tools": {"mail": OPEN}, LIMITS_KEY: {RECORDS_PER_RUN: 3}}
    for count, effect in ((3, "run"), (4, "deny")):
        call = (
            {"model": "crm.lead", "record_ids": list(range(1, count + 1)), "values": {"color": 1}}
            if tool == "update_records"
            else {"model": "crm.lead", "records": [{"name": str(i)} for i in range(count)]}
        )
        # Also for a call held for a person: nobody is asked for nothing.
        for rules in ([], [_on("create_record", "approval")]) if effect == "deny" else ([],):
            case = Case("b", rules, (tool, call), effect, offered=True, frame=frame)
            engine, isolated, _held, gateway = await _effects(app_session, monkeypatch, case)
            assert (engine, isolated, gateway) == (effect,) * 3


@pytest.mark.parametrize("closed", [False, True])
async def test_the_limit_saved_on_the_department_holds_for_the_next_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, closed: bool
) -> None:
    """Whatever the agent's own narrowing says, and under a closed frame."""
    from oc8.api.v1.departments import DepartmentLimitsWriteRequest, set_department_limits
    from oc8.auth.principal import Principal

    seed = parity._seed
    saved = [0]

    async def _seed_and_save(db: Any, tenant: uuid.UUID, case: Case) -> Any:
        agent, conn = await seed(db, tenant, case)
        agent.narrowing = {"tools": {"mail": OPEN}, LIMITS_KEY: {RECORDS_PER_RUN: 2}}
        await db.flush()
        await set_department_limits(
            agent.department_id,
            DepartmentLimitsWriteRequest(records_per_run=saved[0]),
            db,
            Principal(subject="admin", tenant_id=tenant, role="org_admin"),
        )
        return agent, conn

    monkeypatch.setattr(parity, "_seed", _seed_and_save)
    _count_in_a_run(monkeypatch)
    frame = {"tools": {"mail": OPEN}, **({"closed": True} if closed else {})}
    for limit, count, effect in ((7, 7, "run"), (7, 8, "deny"), (0, 20, "run")):
        saved[0] = limit
        ids = list(range(1, count + 1))
        call = ("update_records", {"model": "crm.lead", "record_ids": ids, "values": {"color": 1}})
        # The refusal says where the limit is set.
        says = "Records one run may change" if effect == "deny" else ""
        case = Case("s", [], call, effect, offered=True, frame=frame, says=says)
        engine, isolated, _held, gateway = await _effects(app_session, monkeypatch, case)
        assert (engine, isolated, gateway) == (effect,) * 3


async def test_every_bulk_record_must_have_been_read(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway has no read-before-write gate, for single calls either."""
    case = Case(
        "rbw",
        [],
        BY_IDS,
        "deny",
        offered=True,
        config={"read_before_write": True},
        says="crm.lead 1, crm.lead 2",
    )
    engine, _offered = await parity._engine(app_session, monkeypatch, case)
    tool, held, _ = await parity._isolated(app_session, case)
    assert (engine, tool, held) == ("deny",) * 3


async def test_the_live_log_names_every_record(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = Case("log", [], BY_IDS, "run", offered=True)
    await _all(app_session, monkeypatch, case)
    for messages in await _rows(app_session, m.ActivityEvent.message):
        assert any("Bearbeitet 2 x Lead (#1, #2)" in text for text in messages), messages


# ------------------------------------------------------------ nested deletes


def _write(command: Any, field: str = "order_line") -> tuple[str, dict[str, Any]]:
    return "update_record", {"model": "sale.order", "record_id": 7, "values": {field: command}}


DELETES = [
    [[2, 5]],
    [[3, 5]],
    [[5]],
    [[6, 0, [1]]],
    [4, 5],
    False,
    None,
    [[1, 5, {"x_ids": False}]],
]


@pytest.mark.parametrize("command", DELETES, ids=[json.dumps(d) for d in DELETES])
async def test_nested_delete_needs_the_delete_approval(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, command: Any
) -> None:
    cards: list[dict[str, Any]] = []
    case = Case("n", [], _write(command), "park", offered=True, basic="selbststaendig")
    await _all(app_session, monkeypatch, case, cards)
    assert {c["risk_tier"] for c in cards} == {"destructive"}


async def test_a_bulk_update_may_hide_a_delete_too(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = [{"id": 1, "values": {"note": "x"}}, {"id": 2, "values": {"order_line": [[2, 9]]}}]
    call = ("update_records", {"model": "sale.order", "updates": updates})
    await _all(app_session, monkeypatch, Case("nb", [], call, "park", offered=True))


async def test_never_deletes_refuses_a_nested_delete(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    never = _on("delete_record", "never")
    case = Case("nd", [never], _write([[2, 5]]), "deny", offered=True)
    await _all(app_session, monkeypatch, case)
    _OLD["never-old"] = {"tools": {"mail": {**OPEN, "only": ["get_record", "update_record"]}}}
    await _all(app_session, monkeypatch, Case("never-old", [], _write([[2, 5]]), "deny", True))


async def test_a_list_field_nobody_declared_is_held_by_its_command(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No pattern knows this name. The bridge refuses `false` for it and asks
    for this form."""
    call = _write([[5]], "x_studio_positions")
    await _all(app_session, monkeypatch, Case("own", [], call, "park", offered=True))
    never = _on("delete_record", "never")
    await _all(app_session, monkeypatch, Case("own-n", [never], call, "deny", offered=True))


async def test_an_acknowledged_delete_rule_lets_a_nested_delete_run(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = _on("delete_record", "auto", risk_acknowledged=True)
    await _all(app_session, monkeypatch, Case("ack", [rule], _write([[2, 5]]), "run", offered=True))


PLAIN: list[tuple[str, dict[str, Any]]] = [
    _write([[0, 0, {"product_id": 1, "price_unit": 5}]]),
    _write([[1, 5, {"price_unit": 5, "tax_ids": [[6, 0, [1]]]}]]),
    _write([[4, 5]]),
    _write([]),
    _write([[6, 0, [1, 2]]], "tag_ids"),
    _write(False, "client_order_ref"),
    _write(False, "user_id"),
]


@pytest.mark.parametrize("call", PLAIN, ids=[json.dumps(c[1]["values"]) for c in PLAIN])
async def test_adding_an_order_line_stays_a_plain_update(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    never = _on("delete_record", "never")
    await _all(app_session, monkeypatch, Case("p", [never], call, "run", offered=True))


# ------------------------------------------------------------ record conditions


READ_PATH = {
    "read_tool": "get_record",
    "fixed": {"model": "crm.lead"},
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "response_id": "record.id",
    "field": "record.amount",
}


@pytest.mark.parametrize(
    ("ids", "amounts", "effect"),
    [
        ([1, 2], {1: 10, 2: 20}, "run"),
        ([1, 2], {1: 10, 2: 9000}, "park"),
        # Only three reads per call: the fourth record is unknown.
        ([1, 2, 3, 4], {1: 10, 2: 10, 3: 10, 4: 10}, "park"),
    ],
)
async def test_a_record_condition_must_hold_for_every_record(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    ids: list[int],
    amounts: dict[int, int],
    effect: str,
) -> None:
    condition = {
        "field": {"source": "record", "check_path": READ_PATH},
        "type": "number",
        "op": "lte",
        "value": 100,
        "then": "auto",
    }
    rule = _on("update_record", "approval", conditions=[condition])
    call = ("update_records", {"model": "crm.lead", "record_ids": ids, "values": {"color": 1}})
    records = {i: {"id": i, "amount": a} for i, a in amounts.items()}
    await _all(
        app_session, monkeypatch, Case("rc", [rule], call, effect, offered=True, records=records)
    )


# ------------------------------------------------------- unclear, card, no seam


@pytest.mark.parametrize(
    "arguments",
    [
        {"model": "crm.lead"},
        {"model": "crm.lead", "updates": []},
        {"model": "crm.lead", "updates": "[]"},
        {"model": "crm.lead", "updates": [{"id": 1, "vals": {}}]},
        {"model": "crm.lead", "updates": [{"id": 1, "values": {}}], "values": {"a": 1}},
        {"model": "crm.lead", "record_ids": [1], "updates": [{"id": 1, "values": {}}]},
        {"model": "crm.lead", "record_ids": list(range(1, 102)), "values": {"a": 1}},
    ],
)
async def test_a_bulk_call_nobody_can_read_is_refused(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any]
) -> None:
    case = Case("x", [], ("update_records", arguments), "deny", offered=True, says="cannot be read")
    await _all(app_session, monkeypatch, case)


async def test_the_card_says_what_will_happen_and_the_approved_call_runs(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    updates = [
        {"id": 1, "values": {"order_line": [[1, 4, {"price_unit": 700, "product_uom_qty": 1}]]}},
        {
            "id": 2,
            "values": {
                "order_line": [[2, 9], [1, 5, {"price_unit": 500, "product_uom_qty": 1}]],
            },
        },
    ]
    call = ("update_records", {"model": "sale.order", "updates": updates})
    case = Case("card", [], call, "park", offered=True)
    await _all(app_session, monkeypatch, case)
    details = [d for found in await _rows(app_session, m.ApprovalRequest.detail) for d in found]
    assert len(details) == 3
    assert all(
        "This one call changes 2 records with a total value of 1,200.00." in d
        and "It also deletes 1 linked record." in d
        for d in details
    )
    effect = await parity._gateway(
        app_session, case, resolved_tool_approvals=[parity._approval(*call)]
    )
    assert effect == "run"


async def test_a_connection_without_the_seams_behaves_as_before(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = [
        _on("create_record", "never"),
        _rule("r2", {"tool": "delete_record", "connection": "mail"}, "never"),
    ]
    config = {"bulk_tools": {}, "linked_deletes": {}}
    for call in (LEADS, _write([[2, 5]]), ("update_records", {"model": "crm.lead"})):
        case = Case("s", rules, call, "run", offered=True, config=config)
        await _all(app_session, monkeypatch, case)


# -------------------------------------------- one name may not speak for another


@pytest.mark.parametrize("key", ["id", "record_id"])
@pytest.mark.parametrize("tool", ["create_records", "update_records"])
async def test_a_stray_id_cannot_make_many_records_count_as_one(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, tool: str, key: str
) -> None:
    """An id beside the list would name the same record for every entry."""
    own: dict[str, Any] = (
        {"records": [{"name": str(i)} for i in range(6)]}
        if tool == "create_records"
        else {"record_ids": [1, 2, 3, 4, 5, 6], "values": {"color": 1}}
    )
    call = (tool, {"model": "crm.lead", key: 9, **own})
    case = Case("stray", [], call, "deny", offered=True, says="cannot be read")
    await _all(app_session, monkeypatch, case)


@pytest.mark.parametrize(
    ("state", "effect", "offered"), [("approval", "park", True), ("never", "deny", False)]
)
async def test_a_rule_on_the_bulk_tool_never_loosens_one_on_the_single_tool(
    app_session: AppSessionFactory,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    effect: str,
    offered: bool,
) -> None:
    single = _on("create_record", state)
    loose = _rule(
        "r2",
        {"connection": "mail", "tool": "create_records"},
        "auto",
        conditions=[_model("crm.lead", "auto")],
    )
    case = Case("loose", [single, loose], LEADS, effect, offered=offered)
    await _all(app_session, monkeypatch, case)


@pytest.mark.parametrize(("state", "effect"), [("approval", "park"), ("never", "deny")])
async def test_a_condition_on_the_single_tool_holds_beside_a_bulk_auto(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, state: str, effect: str
) -> None:
    single = _on("create_record", "auto", conditions=[_model("crm.lead", state)])
    loose = _rule("r2", {"connection": "mail", "tool": "create_records"}, "auto")
    case = Case("loose-c", [single, loose], LEADS, effect, offered=True)
    await _all(app_session, monkeypatch, case)


async def test_a_rule_on_the_bulk_tool_may_tighten(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    single = _on("create_record", "auto")
    tight = _rule("r2", {"connection": "mail", "tool": "create_records"}, "approval")
    case = Case("tight", [single, tight], LEADS, "park", offered=True)
    await _all(app_session, monkeypatch, case)


async def test_a_delete_rule_is_not_answered_with_the_outer_record(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both rules read the same path. What it finds is the order's, and says
    nothing about the line that would be deleted."""
    path = {**READ_PATH, "fixed": {"model": "sale.order"}}

    def _condition(op: str, then: str) -> dict[str, Any]:
        field = {"source": "record", "check_path": path}
        return {"field": field, "type": "number", "op": op, "value": 100, "then": then}

    update = _on("update_record", "approval", conditions=[_condition("lte", "auto")])
    scope = {"connection": "mail", "tool": "delete_record"}
    records = {7: {"id": 7, "amount": 10}}
    for conditions, state, effect in (
        ([_condition("lte", "auto")], "approval", "park"),
        ([_condition("gt", "never")], "auto", "deny"),
    ):
        delete = _rule("r2", scope, state, conditions=conditions, risk_acknowledged=True)
        case = Case(
            "outer", [update, delete], _write([[2, 5]]), effect, offered=True, records=records
        )
        await _all(app_session, monkeypatch, case)
