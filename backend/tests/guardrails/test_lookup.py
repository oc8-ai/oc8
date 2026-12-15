"""`oc8.guardrails.lookup`: the record lookup before a call -- read the
record the call acts on through the rule's stored check path, with the
agent's own read tool, under a strict timeout, and turn every failure into
doubt."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agent.usage_limits import used
from oc8.authz.pdp import UsageLimit
from oc8.guardrails import lookup
from oc8.guardrails.compare import FieldValue
from oc8.guardrails.evaluate import evaluate_rules
from oc8.guardrails.facts import call_facts, field_key
from oc8.guardrails.lookup import (
    LOOKUP_EVENT,
    LookupResult,
    ReadCaller,
    audit_lookups,
    lookup_permitted,
    planned,
    read_request,
    read_value,
    resolve_record_facts,
)
from oc8.guardrails.model import (
    CheckPath,
    FieldRef,
    GuardrailRule,
    RuleStatus,
    own_action_id,
    rule_hash,
)
from oc8.guardrails.runtime import GuardrailContext, context_from
from tests.conftest import AppSessionFactory

OPEN = {"enabled": True, "read": True, "modify": True}
SCOPES: dict[str, Any] = {"read": ["get_record"], "modify": ["update_record"]}
READ_ONLY: dict[str, Any] = {"readOnlyHint": True}
DOUBT = FieldValue(True, False, None)
TENANT, AGENT = uuid.uuid4(), uuid.uuid4()


def path(field: str = "record.amount_total", **extra: Any) -> CheckPath:
    data: dict[str, Any] = {
        "read_tool": "get_record",
        "from_call": {"record_id": "record_id"},
        "id_arg": "record_id",
        "fixed": {"model": "account.move", "fields": ["amount_total"]},
        "response_id": "record.id",
        "field": field,
    }
    data.update(extra)
    return CheckPath.model_validate(data)


PATH = path()
KEY = field_key(FieldRef(source="record", check_path=PATH))


def rec_cond(cp: CheckPath, *, typ: str = "number", op: str = "gt", value: Any = 2000) -> Any:
    return {
        "field": {"source": "record", "check_path": cp.model_dump(mode="json")},
        "type": typ,
        "op": op,
        "value": value,
        "then": "approval",
    }


def rule(rid: str, scope: dict[str, Any], state: str | None, **extra: Any) -> dict[str, Any]:
    return {"id": rid, "scope": scope, "state": state, "accepted": True, **extra}


UPDATE = {"connection": "odoo", "tool": "update_record"}
READ = {"connection": "odoo", "tool": "get_record"}


def ctx_of(
    *rules: dict[str, Any],
    own_actions: list[dict[str, Any]] | None = None,
    frame: dict[str, Any] | None = None,
    unchecked: tuple[str, ...] = (),
    details: dict[str, dict[str, Any]] | None = None,
) -> Any:
    p = {
        "guardrails": {
            "schema_version": 1,
            "basic": "ausgewogen",
            "rules": list(rules),
            "own_actions": own_actions or [],
        },
        "narrowing": {"tools": {"odoo": OPEN}},
        "definition": {},
    }
    statuses = {
        r["id"]: RuleStatus(
            rule_hash=rule_hash(GuardrailRule.model_validate(r)),
            check="checkable",
            detail=(details or {}).get(r["id"], {}),
        )
        for r in rules
        if r["id"] not in unchecked
    }
    return context_from(payload=p, frame=frame or {}, statuses=statuses, agent_threshold_eur=None)


DEFAULT_CTX = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]))


class Reader:
    """A fake `call_read` that records each call and answers `reply`."""

    def __init__(self, reply: Any = None, *, sleep: float = 0.0, fail: bool = False) -> None:
        self.reply = reply
        self.sleep = sleep
        self.fail = fail
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, tool: str, arguments: dict[str, Any]) -> str:
        self.reads.append((tool, arguments))
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if self.fail:
            raise RuntimeError("connection reset")
        if isinstance(self.reply, str):
            return self.reply
        if callable(self.reply):
            return json.dumps(self.reply(tool, arguments))
        return json.dumps(self.reply)


async def resolve(
    *,
    args: Mapping[str, Any],
    reply: Any = None,
    ctx: GuardrailContext | None = None,
    reader: Reader | None = None,
    scopes: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
    annotations: Mapping[str, Any] | None = READ_ONLY,
    attribute_specs: Sequence[Mapping[str, Any]] = (),
    tenant_id: uuid.UUID = TENANT,
    agent_id: uuid.UUID = AGENT,
) -> tuple[dict[tuple[str, str], FieldValue], list[LookupResult], Reader]:
    reader = reader or Reader(reply)
    vals, res = await resolve_record_facts(
        ctx or DEFAULT_CTX,
        tenant_id=tenant_id,
        agent_id=agent_id,
        connection="odoo",
        tool="update_record",
        tier="write",
        right="modify",
        arguments=args,
        scopes=SCOPES if scopes is None else scopes,
        config=config,
        annotations_of=lambda _tool: annotations,
        value_spec=None,
        attribute_specs=attribute_specs,
        call_read=reader,
    )
    return vals, res, reader


GOOD = {"record": {"id": 412, "amount_total": 3240.0}}


# ------------------------------------------------------------------ the read


async def test_reads_with_the_stored_path_and_compares() -> None:
    vals, res, reader = await resolve(args={"record_id": 412}, reply=GOOD)
    assert reader.reads == [
        ("get_record", {"model": "account.move", "record_id": 412, "fields": ["amount_total"]})
    ]
    assert vals[KEY] == FieldValue(True, True, 3240.0)
    assert res[0].status == "ok"
    assert res[0].record_id == 412 and res[0].rule_ids == ("r1",)
    assert res[0].read_tool == "get_record" and res[0].key == KEY


@pytest.mark.parametrize(
    "reply,status",
    [
        ("not json", "unparseable"),
        ('Here it is: {"record": {}}', "unparseable"),
        ({"records": [{"id": 1}, {"id": 2}]}, "id_mismatch"),
        ({"record": {"id": 999, "amount_total": 1.0}}, "id_mismatch"),
        ({"record": {"id": 412, "amount_total": False}}, "missing"),
        ({"record": {"id": 412, "amount_total": [3, "x"]}}, "ambiguous"),
        ({"record": {"id": 412, "amount_total": {"a": 1}}}, "ambiguous"),
        ({"record": {"id": 412, "amount_total": None}}, "missing"),
        ({"record": {"id": 412}}, "missing"),
        ({"record": [{"id": 412, "amount_total": 1.0}, {"id": 412}]}, "ambiguous"),
        ({"record": {"id": True, "amount_total": 1.0}}, "id_mismatch"),
    ],
)
async def test_bad_responses_are_doubt(reply: Any, status: str) -> None:
    vals, res, _ = await resolve(args={"record_id": 412}, reply=reply)
    assert res[0].status == status
    assert vals[KEY] == DOUBT


async def test_string_and_int_ids_compare_as_text() -> None:
    vals, res, _ = await resolve(
        args={"record_id": "412"}, reply={"record": {"id": 412, "amount_total": 5.0}}
    )
    assert res[0].status == "ok" and vals[KEY] == FieldValue(True, True, 5.0)


async def test_timeout_is_doubt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_S", 0.05)
    started = time.monotonic()
    vals, res, reader = await resolve(args={"record_id": 412}, reader=Reader(GOOD, sleep=10))
    assert time.monotonic() - started < 1.0
    assert res[0].status == "timeout" and vals[KEY] == DOUBT
    assert len(reader.reads) == 1


async def test_budget_skips_later_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the budget per call, later reads are skipped (doubt), not made."""
    monkeypatch.setattr(lookup, "LOOKUP_BUDGET_S", 0.05)
    other = path("record.state", fixed={"model": "account.move"})
    ctx = ctx_of(
        rule(
            "r1",
            UPDATE,
            "auto",
            conditions=[rec_cond(PATH), rec_cond(other, typ="text", op="eq", value="x")],
        )
    )
    vals, res, reader = await resolve(
        args={"record_id": 412}, ctx=ctx, reader=Reader(GOOD, sleep=10)
    )
    assert [r.status for r in res] == ["timeout", "skipped"]
    assert len(reader.reads) == 1
    assert all(v == DOUBT for v in vals.values())


async def test_exception_is_doubt() -> None:
    vals, res, _ = await resolve(args={"record_id": 412}, reader=Reader(GOOD, fail=True))
    assert res[0].status == "error" and vals[KEY] == DOUBT


async def test_guard_mismatch_is_not_applicable() -> None:
    guarded = path(call_guard={"model": "account.move"})
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(guarded)]))
    key = field_key(FieldRef(source="record", check_path=guarded))
    vals, res, reader = await resolve(
        args={"model": "res.partner", "record_id": 412}, ctx=ctx, reply=GOOD
    )
    assert reader.reads == []
    assert res[0].status == "not_applicable"
    assert vals[key] == FieldValue(False, False, None)


async def test_guard_missing_is_doubt() -> None:
    guarded = path(call_guard={"model": "account.move"})
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(guarded)]))
    key = field_key(FieldRef(source="record", check_path=guarded))
    vals, res, reader = await resolve(args={"record_id": 412}, ctx=ctx, reply=GOOD)
    assert reader.reads == [] and res[0].status == "guard" and vals[key] == DOUBT


async def test_guard_match_reads() -> None:
    guarded = path(call_guard={"model": "account.move"})
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(guarded)]))
    _, res, reader = await resolve(
        args={"model": "account.move", "record_id": 412}, ctx=ctx, reply=GOOD
    )
    assert res[0].status == "ok" and len(reader.reads) == 1


async def test_missing_id_is_doubt_and_reads_nothing() -> None:
    vals, res, reader = await resolve(args={}, reply=GOOD)
    assert res[0].status == "no_id" and vals[KEY] == DOUBT and reader.reads == []


@pytest.mark.parametrize("bad", [None, True, "", 4.5, [412], {"id": 412}])
def test_read_request_needs_an_int_or_text_id(bad: Any) -> None:
    assert read_request(PATH, {"record_id": bad}) == "no_id"


def test_read_request_merges_fixed_and_from_call() -> None:
    cp = path(from_call={"record_id": "ids.main", "company": "ctx.company"})
    req = read_request(cp, {"ids": {"main": 7}, "ctx": {"company": 1}})
    assert not isinstance(req, str)
    assert req.arguments == {
        "model": "account.move",
        "fields": ["amount_total"],
        "record_id": 7,
        "company": 1,
    }
    assert req.record_id == 7
    assert read_request(cp, {"ids": {"main": 7}, "ctx": {"company": [1]}}) == "guard"


def test_read_request_guard_of_another_type_is_doubt() -> None:
    cp = path(call_guard={"company": 1})
    assert read_request(cp, {"company": "1", "record_id": 1}) == "guard"
    assert read_request(cp, {"company": True, "record_id": 1}) == "guard"
    assert read_request(cp, {"company": 2, "record_id": 1}) == "not_applicable"


# ------------------------------------------------------------------ read_value


def test_read_value_keeps_false_for_a_boolean() -> None:
    out = json.dumps({"record": {"id": 1, "flag": False}})
    assert read_value(path("record.flag"), out, 1, boolean=True) == (
        FieldValue(True, True, False),
        "ok",
    )
    assert read_value(path("record.flag"), out, 1)[1] == "missing"


def test_read_value_through_a_list_is_ambiguous() -> None:
    out = json.dumps({"record": {"id": 1, "lines": [{"p": 1}, {"p": 2}]}})
    assert read_value(path("record.lines.p"), out, 1)[1] == "ambiguous"


def test_read_value_id_through_a_list_is_ambiguous() -> None:
    out = json.dumps({"records": [{"id": 1, "amount_total": 1}]})
    cp = path("records.amount_total", response_id="records.id")
    assert read_value(cp, out, 1)[1] == "ambiguous"


# ------------------------------------------------------------------ read only


async def test_refuses_a_write_tool() -> None:
    scopes = {"read": [], "modify": ["update_record", "get_record"]}
    vals, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, scopes=scopes)
    assert res[0].status == "refused" and vals[KEY] == DOUBT and reader.reads == []


async def test_refuses_an_unknown_tool() -> None:
    _, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, scopes={})
    assert res[0].status == "refused" and reader.reads == []


@pytest.mark.parametrize(
    "annotations",
    [
        {"readOnlyHint": False},
        {"readOnlyHint": True, "destructiveHint": True},
        {"destructiveHint": True},
    ],
)
async def test_refuses_readonly_false_or_destructive_annotation(
    annotations: dict[str, Any],
) -> None:
    _, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, annotations=annotations)
    assert res[0].status == "refused" and reader.reads == []


@pytest.mark.parametrize(
    "config",
    [
        {"outward_tools": ["get_record"]},
        # Skipped as outward for these arguments, still never called.
        {"outward_tools": ["get_record"], "outward_skip_spec": {"get_record": {}}},
        {"destructive_tools": ["get_record"]},
        {"irreversible_tools": ["get_record"]},
    ],
)
async def test_refuses_outward_or_destructive_config(config: dict[str, Any]) -> None:
    _, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, config=config)
    assert res[0].status == "refused" and reader.reads == []


@pytest.mark.parametrize("state", ["approval", "never"])
async def test_refuses_a_read_the_agent_may_not_run_alone(state: str) -> None:
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]),
        rule("r2", READ, state),
    )
    _, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, ctx=ctx)
    assert res[0].status == "refused" and reader.reads == []


async def test_refuses_a_read_matching_an_own_action_marked_never() -> None:
    """`static_state` ignores own-action rules; the lookup's own arguments
    are matched against them too."""
    match = {"model": "account.move"}
    oa = {
        "id": own_action_id("odoo", "get_record", match),
        "label": "Read invoices",
        "connection": "odoo",
        "tool": "get_record",
        "match": match,
    }
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]),
        rule("r2", {**READ, "own_action": oa["id"]}, "never"),
        own_actions=[oa],
    )
    _, res, reader = await resolve(args={"record_id": 412}, reply=GOOD, ctx=ctx)
    assert res[0].status == "refused" and reader.reads == []


def test_permitted_for_a_plain_read() -> None:
    assert lookup_permitted(
        DEFAULT_CTX,
        connection="odoo",
        read_tool="get_record",
        scopes=SCOPES,
        config=None,
        annotations=READ_ONLY,
        arguments={"record_id": 1},
        value_spec=None,
        attribute_specs=(),
    )
    # Another connection the agent does not have.
    assert not lookup_permitted(
        DEFAULT_CTX,
        connection="mail",
        read_tool="get_record",
        scopes=SCOPES,
        config=None,
        annotations=READ_ONLY,
        arguments={"record_id": 1},
        value_spec=None,
        attribute_specs=(),
    )


def test_a_lookup_reads_the_recipients_as_the_gate_does(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tightening recipients rule on the connection holds an undeclared
    read (doubt), and does not apply to one the capa declares without
    recipients."""
    from oc8.guardrails import lookup

    cond = {
        "field": {"source": "recipients"},
        "type": "text",
        "op": "all_in_domains",
        "value": ["evil.de"],
        "then": "never",
    }
    ctx = ctx_of(rule("t", {"connection": "odoo"}, "auto", conditions=[cond]))
    capa = {"_plugin_name": "odoo_mcp", "_connection_key": "primary"}

    def permitted() -> bool:
        return lookup_permitted(
            ctx,
            connection="odoo",
            read_tool="get_record",
            scopes=SCOPES,
            config=capa,
            annotations=READ_ONLY,
            arguments={"record_id": 1},
            value_spec=None,
            attribute_specs=(),
        )

    monkeypatch.setattr(lookup, "declared_recipient_fields", lambda _cfg: None)
    assert not permitted()
    monkeypatch.setattr(lookup, "declared_recipient_fields", lambda _cfg: {"get_record": ()})
    assert permitted()


# ------------------------------------------------------------------ cap, dedup


async def test_caps_reads_per_call() -> None:
    paths = [path(f"record.f{i}", fixed={"model": "account.move", "n": i}) for i in range(4)]
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(cp) for cp in paths]))

    def reply(_tool: str, args: dict[str, Any]) -> Any:
        return {"record": {"id": 412, **{f"f{i}": i + 1 for i in range(4)}}}

    vals, res, reader = await resolve(args={"record_id": 412}, ctx=ctx, reply=reply)
    assert len(reader.reads) == 3
    assert [r.status for r in res] == ["ok", "ok", "ok", "skipped"]
    last = field_key(FieldRef(source="record", check_path=paths[3]))
    assert vals[last] == DOUBT


async def test_same_request_is_read_once() -> None:
    other = path("record.state")
    ctx = ctx_of(
        rule(
            "r1",
            UPDATE,
            "auto",
            conditions=[rec_cond(PATH), rec_cond(other, typ="text", op="eq", value="posted")],
        ),
        rule("r2", UPDATE, None, conditions=[rec_cond(PATH, value=100)]),
    )
    reply = {"record": {"id": 412, "amount_total": 3240.0, "state": "posted"}}
    vals, res, reader = await resolve(args={"record_id": 412}, ctx=ctx, reply=reply)
    assert len(reader.reads) == 1
    assert vals[KEY] == FieldValue(True, True, 3240.0)
    assert vals[field_key(FieldRef(source="record", check_path=other))] == FieldValue(
        True, True, "posted"
    )
    by_key = {r.key: r for r in res}
    assert by_key[KEY].rule_ids == ("r1", "r2")


# ------------------------------------------------------------------ usage


async def test_full_usage_limit_is_doubt(app_session: AppSessionFactory) -> None:
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]),
        rule("r2", READ, "auto", limit={"max": 0, "per": "day"}),
    )
    vals, res, reader = await resolve(
        args={"record_id": 412}, ctx=ctx, reply=GOOD, tenant_id=uuid.uuid4()
    )
    assert res[0].status == "limit" and vals[KEY] == DOUBT and reader.reads == []


async def test_counts_usage(app_session: AppSessionFactory) -> None:
    tenant, agent = uuid.uuid4(), uuid.uuid4()
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]),
        rule("r2", READ, "auto", limit={"max": 5, "per": "day"}),
    )
    _, res, _ = await resolve(
        args={"record_id": 412}, ctx=ctx, reply=GOOD, tenant_id=tenant, agent_id=agent
    )
    assert res[0].status == "ok"
    async with app_session(tenant) as db:
        count = await used(
            db,
            tenant_id=tenant,
            agent_id=agent,
            tool_key="odoo",
            limit=UsageLimit(tools=("get_record",), max=5, per="day"),
            now=dt.datetime.now(dt.UTC),
        )
    assert count == 1


# ------------------------------------------------------------------ planned


def test_planned_ignores_rules_that_do_not_apply() -> None:
    ctx = ctx_of(
        rule("r1", {"connection": "odoo", "tool": "other"}, "auto", conditions=[rec_cond(PATH)])
    )
    assert (
        planned(
            ctx,
            connection="odoo",
            tool="update_record",
            tier="write",
            right="modify",
            arguments={"record_id": 1},
        )
        == []
    )


def test_planned_marks_boolean_conditions() -> None:
    flag = path("record.flag")
    ctx = ctx_of(
        rule(
            "r1",
            UPDATE,
            "auto",
            conditions=[rec_cond(PATH), rec_cond(flag, typ="boolean", op="eq", value=True)],
        )
    )
    plan = planned(
        ctx, connection="odoo", tool="update_record", tier="write", right="modify", arguments={}
    )
    assert plan == [(PATH, ("r1",), False), (flag, ("r1",), True)]


def test_planned_follows_own_actions() -> None:
    match = {"method": "action_post"}
    oa_id = own_action_id("odoo", "update_record", match)
    oa = {
        "id": oa_id,
        "label": "Post",
        "connection": "odoo",
        "tool": "update_record",
        "match": match,
    }
    ctx = ctx_of(
        rule("r1", {**UPDATE, "own_action": oa_id}, "auto", conditions=[rec_cond(PATH)]),
        own_actions=[oa],
    )
    kw: dict[str, Any] = {
        "connection": "odoo",
        "tool": "update_record",
        "tier": "write",
        "right": "modify",
    }
    assert planned(ctx, arguments={"method": "write"}, **kw) == []
    assert planned(ctx, arguments={"method": "action_post"}, **kw) == [(PATH, ("r1",), False)]


# ------------------------------------------------------------------ audit


async def test_audit_stores_only_the_value(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    run_id = uuid.uuid4()
    reply = {"record": {"id": 412, "amount_total": 3240.0, "partner": "SECRET-PARTNER"}}
    _, res, _ = await resolve(args={"record_id": 412, "token": "SECRET-ARG"}, reply=reply)
    failed = LookupResult(
        key=KEY,
        value=DOUBT,
        status="timeout",
        read_tool="get_record",
        record_id=413,
        duration_ms=4000,
        rule_ids=("r1",),
    )
    async with app_session(tenant) as db:
        await audit_lookups(
            db,
            [*res, failed],
            tenant_id=tenant,
            agent_id=AGENT,
            run_id=run_id,
            connection="odoo",
            tool="update_record",
        )
    async with app_session(tenant) as db:
        events = list(
            (
                await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == LOOKUP_EVENT))
            ).scalars()
        )
    assert len(events) == 2
    ok = next(e for e in events if e.resource["status"] == "ok")
    assert ok.category == "authz"
    assert ok.resource == {
        "agent_id": str(AGENT),
        "run_id": str(run_id),
        "connection": "odoo",
        "tool": "update_record",
        "read_tool": "get_record",
        "record_id": 412,
        "rule_ids": ["r1"],
        "status": "ok",
        "value": 3240.0,
        "duration_ms": ok.resource["duration_ms"],
    }
    other = next(e for e in events if e.resource["status"] == "timeout")
    assert "value" not in other.resource
    dumped = json.dumps([e.resource for e in events]) + "".join(str(e.reason or "") for e in events)
    assert "SECRET" not in dumped


# ------------------------------------------------------------------ dates


async def test_datetime_value_compares_as_date() -> None:
    due = path("record.invoice_date_due")
    cond = rec_cond(due, typ="date", op="before", value="2026-12-02")
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[cond]))
    vals, res, _ = await resolve(
        args={"record_id": 412},
        ctx=ctx,
        reply={"record": {"id": 412, "invoice_date_due": "2026-12-01 10:00:00"}},
    )
    assert res[0].status == "ok"
    facts = call_facts(
        connection="odoo",
        tool="update_record",
        tier="write",
        right="modify",
        arguments={"record_id": 412},
        input_schema=None,
        value_spec=None,
        attribute_specs=(),
        refs=[FieldRef(source="record", check_path=due)],
        record_values=vals,
        own_actions=ctx.rules.own_actions,
    )
    verdict = evaluate_rules(ctx.rules, ctx.statuses, facts, today=dt.date(2026, 12, 10))
    assert (verdict.state, verdict.source) == ("approval", "condition")


# ------------------------------------------------------------------ fix round 1

MODEL_SPEC: dict[str, Any] = {"key": "model", "datatype": "string", "extract": {"field": "model"}}


async def test_admin_frame_condition_on_the_read_refuses_the_lookup() -> None:
    """The lookup passes the agent's real gate: a closed admin frame that
    denies reading `hr.employee` refuses a lookup of an employee record."""
    frame = {
        "closed": True,
        "tools": {
            "odoo": {
                **OPEN,
                "conditions": [
                    {
                        "attribute": "model",
                        "datatype": "string",
                        "operator": "==",
                        "value": "hr.employee",
                        "then": "deny",
                    }
                ],
            }
        },
    }
    employee = path(fixed={"model": "hr.employee"})
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(employee)]), frame=frame)
    _, res, reader = await resolve(
        args={"record_id": 412}, ctx=ctx, reply=GOOD, attribute_specs=[MODEL_SPEC]
    )
    assert res[0].status == "refused" and reader.reads == []
    # The same frame lets an invoice be read.
    invoice = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)]), frame=frame)
    _, res, reader = await resolve(
        args={"record_id": 412}, ctx=invoice, reply=GOOD, attribute_specs=[MODEL_SPEC]
    )
    assert res[0].status == "ok" and len(reader.reads) == 1


def _stubborn(late: float) -> ReadCaller:
    """A read that swallows its cancellation and answers `late` s later."""

    async def read(_tool: str, _args: dict[str, Any]) -> str:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(late)
        return json.dumps(GOOD)

    return read


async def test_a_read_that_swallows_cancellation_still_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_S", 0.1)
    reader = Reader()
    stubborn = _stubborn(0.3)

    async def call(tool: str, args: dict[str, Any]) -> str:
        reader.reads.append((tool, args))
        return await stubborn(tool, args)

    started = time.monotonic()
    vals, res, _ = await resolve(args={"record_id": 412}, reader=call)  # type: ignore[arg-type]
    assert time.monotonic() - started < 0.1 + 0.1
    assert res[0].status == "timeout" and vals[KEY] == DOUBT
    await asyncio.sleep(0.4)  # let the stubborn read finish in the background


async def test_the_budget_is_a_wall_for_a_stubborn_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "LOOKUP_BUDGET_S", 0.1)
    started = time.monotonic()
    vals, res, _ = await resolve(args={"record_id": 412}, reader=_stubborn(0.3))  # type: ignore[arg-type]
    assert time.monotonic() - started < 0.1 + 0.1
    assert res[0].status == "timeout" and vals[KEY] == DOUBT
    await asyncio.sleep(0.4)


def _four_paths() -> tuple[list[CheckPath], Any]:
    paths = [path(f"record.f{i}", fixed={"model": "account.move", "n": i}) for i in range(4)]
    return paths, ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(cp) for cp in paths]))


async def test_four_slow_reads_stop_at_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_S", 0.1)
    monkeypatch.setattr(lookup, "LOOKUP_BUDGET_S", 0.15)
    _, ctx = _four_paths()
    reader = Reader(GOOD, sleep=10)
    started = time.monotonic()
    vals, res, _ = await resolve(args={"record_id": 412}, ctx=ctx, reader=reader)
    assert time.monotonic() - started < 0.15 + 0.1
    assert [r.status for r in res] == ["timeout", "timeout", "skipped", "skipped"]
    assert len(reader.reads) == 2
    assert all(v == DOUBT for v in vals.values())


async def test_four_slow_reads_stop_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lookup, "LOOKUP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(lookup, "LOOKUP_BUDGET_S", 1.0)
    _, ctx = _four_paths()
    reader = Reader(GOOD, sleep=10)
    started = time.monotonic()
    _, res, _ = await resolve(args={"record_id": 412}, ctx=ctx, reader=reader)
    assert time.monotonic() - started < 3 * 0.05 + 0.15
    assert [r.status for r in res] == ["timeout", "timeout", "timeout", "skipped"]
    assert len(reader.reads) == 3


@pytest.mark.parametrize("why", ["unaccepted", "unchecked"])
async def test_a_rule_not_in_effect_reads_nothing(why: str) -> None:
    r = rule("r1", UPDATE, "auto", conditions=[rec_cond(PATH)])
    if why == "unaccepted":
        r["accepted"] = False
    ctx = ctx_of(r, unchecked=("r1",) if why == "unchecked" else ())
    kw: dict[str, Any] = {
        "connection": "odoo",
        "tool": "update_record",
        "tier": "write",
        "right": "modify",
    }
    assert planned(ctx, arguments={"record_id": 412}, **kw) == []
    vals, res, reader = await resolve(args={"record_id": 412}, ctx=ctx, reply=GOOD)
    assert reader.reads == [] and res == [] and vals == {}


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity"])
def test_read_value_rejects_non_finite_numbers(raw: str) -> None:
    out = f'{{"record": {{"id": 1, "amount_total": {raw}}}}}'
    assert read_value(PATH, out, 1) == (DOUBT, "unparseable")


async def test_audit_caps_the_record_id(app_session: AppSessionFactory) -> None:
    tenant = uuid.uuid4()
    long = LookupResult(
        key=KEY,
        value=DOUBT,
        status="id_mismatch",
        read_tool="get_record",
        record_id="x" * 500,
        duration_ms=1,
        rule_ids=("r1",),
    )
    async with app_session(tenant) as db:
        await audit_lookups(
            db,
            [long],
            tenant_id=tenant,
            agent_id=AGENT,
            run_id=None,
            connection="odoo",
            tool="update_record",
        )
    async with app_session(tenant) as db:
        event = (
            await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == LOOKUP_EVENT))
        ).scalar_one()
    assert event.resource["record_id"] == "x" * 64


async def test_a_failed_read_logs_only_its_kind(caplog: pytest.LogCaptureFixture) -> None:
    async def fail(_tool: str, _args: dict[str, Any]) -> str:
        raise RuntimeError("password=SECRET-CRED")

    with caplog.at_level("INFO", logger="oc8.guardrails.lookup"):
        _, res, _ = await resolve(args={"record_id": 412}, reader=fail)  # type: ignore[arg-type]
    assert res[0].status == "error"
    assert "RuntimeError" in caplog.text and "get_record" in caplog.text
    assert "SECRET" not in caplog.text


# ------------------------------------------------- an entity from each call

#: A check path whose entity is each call's (`update_record`'s `model`).
FROM_CALL = path(
    from_call={"record_id": "record_id", "model": "model"}, fixed={"fields": ["amount_total"]}
)
FROM_CALL_KEY = field_key(FieldRef(source="record", check_path=FROM_CALL))
TESTED_MOVE = {"tested_entities": ["account.move"]}
_KW: dict[str, Any] = {
    "connection": "odoo",
    "tool": "update_record",
    "tier": "write",
    "right": "modify",
}


def test_an_entity_from_the_call_reads_only_a_tested_entity() -> None:
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(FROM_CALL)]), details={"r1": TESTED_MOVE}
    )
    on_move = {"record_id": 1, "model": "account.move"}
    assert planned(ctx, arguments=on_move, **_KW) == [(FROM_CALL, ("r1",), False)]
    for other in ({"record_id": 1, "model": "hr.payslip"}, {"record_id": 1}, {"model": 7}):
        assert planned(ctx, arguments=other, **_KW) == []


def test_an_entity_from_the_call_without_tested_entities_reads_nothing() -> None:
    ctx = ctx_of(rule("r1", UPDATE, "auto", conditions=[rec_cond(FROM_CALL)]))
    assert planned(ctx, arguments={"record_id": 1, "model": "account.move"}, **_KW) == []


def test_a_fixed_entity_needs_no_tested_entities() -> None:
    assert planned(DEFAULT_CTX, arguments={"record_id": 1}, **_KW) == [(PATH, ("r1",), False)]


def test_a_shared_check_path_reads_only_when_every_rule_tested_the_entity() -> None:
    """The value of one check path serves every rule that compares it: it is
    read only when each of them was tested on the call's entity."""
    r1 = rule("r1", UPDATE, "auto", conditions=[rec_cond(FROM_CALL)])
    r2 = rule("r2", UPDATE, "auto", conditions=[rec_cond(FROM_CALL, value=10)])
    on_move = {"record_id": 1, "model": "account.move"}
    one = ctx_of(r1, r2, details={"r1": TESTED_MOVE, "r2": {"tested_entities": ["sale.order"]}})
    assert planned(one, arguments=on_move, **_KW) == []
    both = ctx_of(r1, r2, details={"r1": TESTED_MOVE, "r2": TESTED_MOVE})
    assert planned(both, arguments=on_move, **_KW) == [(FROM_CALL, ("r1", "r2"), False)]


async def test_an_untested_entity_is_doubt_without_a_read() -> None:
    ctx = ctx_of(
        rule("r1", UPDATE, "auto", conditions=[rec_cond(FROM_CALL)]), details={"r1": TESTED_MOVE}
    )
    good = {"record": {"id": 1, "amount_total": 10}}
    vals, res, reader = await resolve(
        args={"record_id": 1, "model": "hr.payslip"}, ctx=ctx, reply=good
    )
    assert reader.reads == [] and res == [] and FROM_CALL_KEY not in vals
    vals, _res, reader = await resolve(
        args={"record_id": 1, "model": "account.move"}, ctx=ctx, reply=good
    )
    assert len(reader.reads) == 1
    assert vals[FROM_CALL_KEY] == FieldValue(True, True, 10)
