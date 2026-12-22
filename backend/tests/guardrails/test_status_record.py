"""Record rules in the status pipeline: the check of a record condition's
check path (`check_rule`) and the real-example test that makes it
`checkable` (`pending_probe`, `refresh_statuses(tests=)`, `retest`)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from typing import Any

import pytest
from sqlalchemy import select

from oc8 import models as m
from oc8.agents.versioning import publish_version
from oc8.guardrails import status as st
from oc8.guardrails.catalog import ActionEntry, ConnectionActions
from oc8.guardrails.evaluate import in_effect
from oc8.guardrails.legacy import guardrails_json
from oc8.guardrails.model import (
    GuardrailRule,
    GuardrailSet,
    OwnAction,
    RuleStatus,
    own_action_id,
    parse_guardrails,
    rule_hash,
)
from oc8.guardrails.record_source import RecordLookupSpec
from oc8.guardrails.status import RecordTest, check_rule, refresh_statuses, upsert_statuses
from tests.conftest import AppSessionFactory

RW = {"enabled": True, "read": True, "modify": True}

_UPDATE_SCHEMA = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "record_id": {"type": "integer"},
        "values": {"type": "object"},
    },
}


def _action(
    tool: str, tier: Any, right: str, schema: dict[str, Any] | None, label: str = ""
) -> ActionEntry:
    kind: Any = {"read": "read", "write": "write", "destructive": "delete"}[tier]
    return ActionEntry(
        tool=tool,
        label=label or tool.replace("_", " "),
        kind=kind,
        tier=tier,
        right=right,
        fields=(),
        input_schema=schema,
    )


def _catalog(
    *, listed: bool = True, acting_schema: Any = _UPDATE_SCHEMA
) -> list[ConnectionActions]:
    schema = _UPDATE_SCHEMA if listed else None
    acting = acting_schema if listed else None
    return [
        ConnectionActions(
            connection="odoo",
            label="Odoo",
            actions=(
                _action("get_record", "read", "read", schema, "Datensatz lesen"),
                _action("update_record", "write", "modify", acting),
                _action("write_and_read", "write", "modify", schema),
                _action("modify_read", "read", "modify", schema),
            ),
            connection_fields=(),
            schema_known=listed,
        )
    ]


CAT = _catalog()

CHECK_PATH: dict[str, Any] = {
    "read_tool": "get_record",
    "from_call": {"record_id": "record_id"},
    "id_arg": "record_id",
    "fixed": {"model": "account.move"},
    "call_guard": {"model": "account.move"},
    "response_id": "record.id",
    "field": "record.amount_total",
}


def _record(value: float = 5000, **check_path: Any) -> dict[str, Any]:
    return {
        "field": {"source": "record", "check_path": {**CHECK_PATH, **check_path}},
        "type": "number",
        "op": "gt",
        "value": value,
        "then": "approval",
    }


def _raw(rule_id: str = "rec", value: float = 5000, **check_path: Any) -> dict[str, Any]:
    return {
        "id": rule_id,
        "scope": {"connection": "odoo", "tool": "update_record"},
        "state": "auto",
        "conditions": [_record(value, **check_path)],
        "accepted": True,
    }


def _rule(**raw: Any) -> GuardrailRule:
    return GuardrailRule.model_validate({**_raw(), **raw})


# -- check_rule ---------------------------------------------------------------------


def test_record_rule_on_a_connection_scope_is_uncheckable() -> None:
    r = _rule(scope={"connection": "odoo"})
    assert check_rule(r, CAT).detail["reason"] == "record_scope_unsupported"
    kind = _rule(scope={"connection": "odoo", "kind": "write"})
    assert check_rule(kind, CAT).detail["reason"] == "record_scope_unsupported"
    assert check_rule(r, CAT).check == "uncheckable"


@pytest.mark.parametrize("read_tool", ["write_and_read", "modify_read", "not_there"])
def test_record_rule_with_a_write_read_tool_is_uncheckable(read_tool: str) -> None:
    r = _rule(conditions=[_record(read_tool=read_tool)])
    found = check_rule(r, CAT)
    assert (found.check, found.detail["reason"]) == ("uncheckable", "read_tool_not_offered")
    assert found.detail["read_tool"] == read_tool


def test_record_rule_waits_for_its_test() -> None:
    r = _rule()
    assert check_rule(r, CAT) == RuleStatus(rule_hash(r), "pending", {"reason": "test_pending"})


def test_record_rule_without_listing_is_schema_unknown() -> None:
    found = check_rule(_rule(), _catalog(listed=False))
    assert (found.check, found.detail) == ("pending", {"reason": "schema_unknown"})


@pytest.mark.parametrize(
    "acting_schema",
    [{"type": "object"}, {"type": "object", "properties": ["model", "record_id"]}],
    ids=["no-properties", "properties-not-an-object"],
)
def test_a_listed_schema_without_properties_declares_no_arguments(acting_schema: Any) -> None:
    """Fail closed: a listing whose schema cannot be read for arguments
    offers none, so the check path's roots are not offered."""
    found = check_rule(_rule(), _catalog(acting_schema=acting_schema))
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")


def test_a_check_path_reading_what_the_call_does_not_take_is_not_offered() -> None:
    # The record id comes from an argument the acting tool does not declare.
    r = _rule(conditions=[_record(from_call={"record_id": "res_id.value"})])
    found = check_rule(r, CAT)
    assert (found.check, found.detail["reason"]) == ("uncheckable", "field_not_offered")
    assert found.detail["field"] == {"source": "arg", "path": "res_id.value"}
    guard = _rule(conditions=[_record(call_guard={"res_model": "account.move"})])
    assert check_rule(guard, CAT).detail["field"] == {"source": "arg", "path": "res_model"}


@pytest.mark.parametrize(
    "call_guard",
    [{}, {"model": "res.partner"}, {"model": 7}],
    ids=["no-guard", "guard-on-another-entity", "guard-of-another-type"],
)
def test_a_fixed_entity_the_call_also_names_needs_its_guard(call_guard: dict[str, Any]) -> None:
    """A read pinned to `account.move` for a generic tool whose call names
    its own model: without a guard on that model, a call on `res.partner`
    would read the invoice with the partner's id."""
    r = _rule(conditions=[_record(call_guard=call_guard)])
    found = check_rule(r, CAT)
    assert (found.check, found.detail["reason"]) == ("uncheckable", "check_path_unguarded")
    assert found.detail["argument"] == "model"


def test_a_fixed_argument_the_call_does_not_name_needs_no_guard() -> None:
    r = _rule(conditions=[_record(fixed={"fields": "amount_total"}, call_guard={})])
    assert check_rule(r, CAT).detail == {"reason": "test_pending"}


@pytest.mark.parametrize(
    ("response_id", "field"),
    [("record.id", "record.partner_id.name"), ("id", "record.amount_total")],
)
def test_the_field_and_the_id_are_read_from_one_record(response_id: str, field: str) -> None:
    r = _rule(conditions=[_record(response_id=response_id, field=field)])
    found = check_rule(r, CAT)
    assert (found.check, found.detail["reason"]) == ("uncheckable", "record_path_mismatch")


_SEAM = RecordLookupSpec.model_validate(
    {
        "read_tool": "get_record",
        "entity_arg": "model",
        "id_arg": "record_id",
        "response_id": "record.id",
        "record_path": "record",
    }
)


def _capa(
    spec: RecordLookupSpec | None = _SEAM, focus: dict[str, Any] | None = None
) -> list[ConnectionActions]:
    return [
        dataclasses.replace(
            CAT[0],
            capa=True,
            record_lookup=spec,
            focus_spec=focus or {"entity_field": "model", "id_fields": ["record_id"]},
        )
    ]


def test_a_capa_connection_reads_with_its_declared_tool() -> None:
    assert check_rule(_rule(), _capa()).detail == {"reason": "test_pending"}


@pytest.mark.parametrize("spec", [None, _SEAM.model_copy(update={"read_tool": "search_records"})])
def test_a_capa_connection_refuses_any_other_read_tool(spec: RecordLookupSpec | None) -> None:
    """The admin's read scope is not proof enough on a capa connection: the
    capa declares which read gives one record."""
    found = check_rule(_rule(), _capa(spec))
    assert (found.check, found.detail) == (
        "uncheckable",
        {"reason": "read_tool_not_declared", "read_tool": "get_record"},
    )


def test_a_capa_check_path_keeps_the_declared_id() -> None:
    r = _rule(conditions=[_record(response_id="record.partner_id", field="record.amount_total")])
    assert check_rule(r, _capa()).detail["reason"] == "check_path_not_declared"


@pytest.mark.parametrize(
    "check_path",
    [
        {"from_call": {"record_id": "values.partner_id"}},
        {"from_call": {"record_id": "record_id", "values": "values"}},
        {"fixed": {"model": "account.move", "limit": 1}},
    ],
    ids=["id-from-another-argument", "extra-from-call", "extra-fixed"],
)
def test_a_capa_check_path_reads_the_calls_own_record(check_path: dict[str, Any]) -> None:
    """With `record_id` from `values.partner_id`, oc8 would read record 9
    while the call acts on record 5."""
    found = check_rule(_rule(conditions=[_record(**check_path)]), _capa())
    assert (found.check, found.detail) == ("uncheckable", {"reason": "check_path_not_declared"})


def test_a_capa_pairs_the_id_with_the_focus_specs_id_fields() -> None:
    """The pairing reads the catalog's focus spec, which on a capa
    connection is the manifest's (`catalog.action_catalog`)."""
    stale = _capa(focus={"entity_field": "model", "id_fields": ["values"]})
    found = check_rule(_rule(), stale)
    assert found.detail == {"reason": "check_path_not_declared"}


def test_a_capa_read_entity_is_paired_with_the_acting_entity_field() -> None:
    """The acting tool names its entity in `res_model`, the read in `model`:
    a read of `account.move` guarded on `model` would not stop a call on
    `res.partner`, so the guard must be on `res_model`."""
    schema = {"type": "object", "properties": {"res_model": {}, "record_id": {}, "model": {}}}
    catalog = [
        dataclasses.replace(
            _capa(focus={"entity_field": "res_model", "id_fields": ["record_id"]})[0],
            actions=tuple(
                dataclasses.replace(a, input_schema=schema) if a.tool == "update_record" else a
                for a in CAT[0].actions
            ),
        )
    ]
    found = check_rule(_rule(), catalog)
    assert (found.check, found.detail) == (
        "uncheckable",
        {"reason": "check_path_unguarded", "argument": "model"},
    )
    paired = _rule(
        conditions=[_record(call_guard={"res_model": "account.move", "model": "account.move"})]
    )
    assert check_rule(paired, catalog).detail == {"reason": "test_pending"}


def test_a_record_rule_with_an_unoffered_argument_condition_is_uncheckable() -> None:
    arg = {
        "field": {"source": "arg", "path": "nope"},
        "type": "text",
        "op": "eq",
        "value": "x",
        "then": "never",
    }
    r = _rule(conditions=[_record(), arg])
    assert check_rule(r, CAT).detail["reason"] == "field_not_offered"


def _own_action() -> OwnAction:
    match = {"model": "account.move"}
    return OwnAction(
        id=own_action_id("odoo", "update_record", match),
        label="Rechnung ändern",
        connection="odoo",
        tool="update_record",
        match=match,
    )


def test_an_own_action_record_rule_waits_for_its_test() -> None:
    """The own action checks out, so the record condition is what is left:
    its real-example test."""
    oa = _own_action()
    r = _rule(scope={"connection": "odoo", "tool": "update_record", "own_action": oa.id})
    found = check_rule(r, CAT, own_actions=[oa])
    assert (found.check, found.detail["reason"]) == ("pending", "test_pending")
    passed = st._check(r, CAT, [oa], tested=True)
    assert passed.check == "checkable"
    assert passed.detail["how"].startswith("Erkannt am Aufruf 'update_record'")


def test_an_own_action_limit_is_uncheckable() -> None:
    """`limits_for` never counts an own-action rule's limit, so such a rule
    can never be checked."""
    oa = _own_action()
    r = GuardrailRule.model_validate(
        {
            "id": "lim",
            "scope": {"connection": "odoo", "tool": "update_record", "own_action": oa.id},
            "state": None,
            "limit": {"max": 3, "per": "day"},
        }
    )
    found = check_rule(r, CAT, own_actions=[oa])
    assert (found.check, found.detail["reason"]) == ("uncheckable", "limit_scope_unsupported")


# -- in the database ----------------------------------------------------------------


EVIDENCE = {
    "index": 0,
    "read_tool": "get_record",
    "example_id": 412,
    # A label is dropped: the example is shown by its id only (D1).
    "example_label": "RE-2026-0412",
    "value": 3240.0,
    "tested_at": "2026-12-10T09:00:00+00:00",
}


async def _agent(
    app_session: AppSessionFactory,
    rules: list[dict[str, Any]],
    *,
    publish: bool = True,
    own_actions: list[OwnAction] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = uuid.uuid4()
    async with app_session(tenant) as db:
        dept = m.Department(tenant_id=tenant, name="Buchhaltung", frame={"tools": {"odoo": RW}})
        db.add(dept)
        await db.flush()
        gs = parse_guardrails(
            {
                "schema_version": 1,
                "basic": "ausgewogen",
                "rules": rules,
                "own_actions": [a.model_dump(mode="json") for a in own_actions or []],
            },
            strict=True,
        )
        agent = m.Agent(
            tenant_id=tenant,
            department_id=dept.id,
            name="Bea",
            narrowing={"tools": {"odoo": RW}},
            definition={},
            guardrails=guardrails_json(gs),
        )
        db.add(agent)
        await db.flush()
        await upsert_statuses(db, agent=agent, gs=gs, catalog=CAT, member_id=None)
        if publish:
            await publish_version(db, agent, origin="system")
        return tenant, agent.id


class _Tester:
    """Stands in for `record_source.probe_check_path` (Task 6)."""

    def __init__(self, answer: RecordTest | None) -> None:
        self.answer = answer
        self.calls: list[tuple[str, Any]] = []
        self.entities: list[Any] = []

    async def __call__(
        self,
        db: Any,
        agent: m.Agent,
        rule: GuardrailRule,
        *,
        member_id: uuid.UUID | None,
        example_id: Any = None,
        entity: Any = None,
    ) -> RecordTest | None:
        self.calls.append((rule.id, example_id))
        self.entities.append(entity)
        return self.answer


@pytest.fixture(autouse=True)
def _catalog_of_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _agent_catalog(db: Any, agent: Any) -> Any:
        return CAT

    monkeypatch.setattr(st, "agent_catalog", _agent_catalog)


def _tester(monkeypatch: pytest.MonkeyPatch, answer: RecordTest | None) -> _Tester:
    tester = _Tester(answer)
    monkeypatch.setattr(st, "_tester", tester)
    return tester


PASS = RecordTest(ok=True, reason="ok", evidence=[EVIDENCE])


async def _rows(
    app_session: AppSessionFactory, tenant: uuid.UUID
) -> dict[tuple[str, str], m.AgentGuardrailRuleStatus]:
    async with app_session(tenant) as db:
        rows = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalars().all()
        return {(r.rule_id, r.rule_hash): r for r in rows}


async def _row(
    app_session: AppSessionFactory, tenant: uuid.UUID, raw: dict[str, Any]
) -> m.AgentGuardrailRuleStatus:
    rule = GuardrailRule.model_validate(raw)
    return (await _rows(app_session, tenant))[(rule.id, rule_hash(rule))]


async def _refresh(app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID) -> Any:
    async with app_session(tenant) as db:
        return await refresh_statuses(db, tenant_id=tenant, agent_id=agent_id)


async def _events(app_session: AppSessionFactory, tenant: uuid.UUID, action: str) -> list[Any]:
    async with app_session(tenant) as db:
        return list(
            (await db.execute(select(m.AuditEvent).where(m.AuditEvent.action == action))).scalars()
        )


@pytest.mark.asyncio
async def test_passing_test_makes_it_checkable(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    tester = _tester(monkeypatch, PASS)
    await _refresh(app_session, tenant, agent_id)
    assert tester.calls == [("rec", None)]
    row = await _row(app_session, tenant, _raw())
    assert row.check == "checkable"
    assert row.check_path is not None
    assert row.check_path["conditions"][0]["value"] == 3240.0
    assert "example_label" not in row.check_path["conditions"][0]
    assert "RE-2026-0412" not in repr(row.detail) + repr(row.check_path)
    assert "aus dem Datensatz" in row.detail["how"]
    assert row.detail["how"] == (
        "Feld 'amount_total' aus dem Datensatz, vor dem Aufruf gelesen mit 'Datensatz lesen'"
    )
    assert row.detail["how_en"] == (
        "Field 'amount_total' of the record, read with 'Datensatz lesen' before the call"
    )


@pytest.mark.asyncio
async def test_the_test_is_audited_without_the_value_or_the_id(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_id = "x" * 100
    noisy = {**EVIDENCE, "example_id": long_id, "record": {"secret": "leak"}}
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, RecordTest(ok=True, reason="ok", evidence=[noisy]))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _raw())
    assert row.check_path is not None
    [kept] = row.check_path["conditions"]
    assert set(kept) == {"index", "read_tool", "example_id", "entity", "value", "tested_at"}
    assert kept["example_id"] == "x" * 64
    [event] = await _events(app_session, tenant, st.TESTED)
    assert event.resource["conditions"] == [
        {
            "index": 0,
            "field": "record.amount_total",
            "read_tool": "get_record",
            "entity": None,
        }
    ]
    assert event.resource["asked_by"] is None
    assert event.resource["ok"] is True
    assert "leak" not in repr(event.resource)


@pytest.mark.asyncio
async def test_failed_test_is_uncheckable_and_final(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    tester = _tester(monkeypatch, RecordTest(ok=False, reason="missing", evidence=[]))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _raw())
    assert (row.check, row.detail) == (
        "uncheckable",
        {"reason": "test_failed", "failure": "missing"},
    )
    assert row.check_path is None
    await _refresh(app_session, tenant, agent_id)
    assert len(tester.calls) == 1


@pytest.mark.asyncio
async def test_transient_failure_stays_pending(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    async with app_session(tenant) as db:
        row = (await db.execute(select(m.AgentGuardrailRuleStatus))).scalar_one()
        assert (row.check, row.detail) == ("pending", {"reason": "test_pending"})
        row.updated_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _raw())
    assert row.check == "pending"
    assert row.updated_at > dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1)


@pytest.mark.asyncio
async def test_a_failure_the_test_cannot_place_stays_pending(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, RecordTest(ok=False, reason="timeout", evidence=[]))
    await _refresh(app_session, tenant, agent_id)
    assert (await _row(app_session, tenant, _raw())).check == "pending"


@pytest.mark.asyncio
async def test_a_tester_that_raises_leaves_the_rule_pending(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])

    async def _boom(*args: Any, **kwargs: Any) -> RecordTest | None:
        raise RuntimeError("bridge down")

    monkeypatch.setattr(st, "_tester", _boom)
    await _refresh(app_session, tenant, agent_id)
    assert (await _row(app_session, tenant, _raw())).check == "pending"


@pytest.mark.asyncio
async def test_accepted_and_tested_takes_effect_without_republish(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, PASS)
    assert await _refresh(app_session, tenant, agent_id) == ["rec"]
    row = await _row(app_session, tenant, _raw())
    assert row.effective_since is not None
    [event] = await _events(app_session, tenant, st.TOOK_EFFECT)
    assert event.resource["rule_id"] == "rec"


@pytest.mark.asyncio
async def test_unaccepted_tested_rule_is_not_in_effect(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = {**_raw(), "accepted": False}
    tenant, agent_id = await _agent(app_session, [raw])
    _tester(monkeypatch, PASS)
    assert await _refresh(app_session, tenant, agent_id) == []
    row = await _row(app_session, tenant, raw)
    assert row.check == "checkable"
    status = RuleStatus(row.rule_hash, "checkable", row.detail)
    assert not in_effect(GuardrailRule.model_validate(raw), status)
    assert await _events(app_session, tenant, st.TOOK_EFFECT) == []


@pytest.mark.asyncio
async def test_editing_the_field_needs_a_new_test(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, PASS)
    await _refresh(app_session, tenant, agent_id)
    edited = _raw(field="record.amount_untaxed")
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        gs = parse_guardrails({"schema_version": 1, "rules": [edited]}, strict=True)
        agent.guardrails = guardrails_json(gs)
        await upsert_statuses(db, agent=agent, gs=gs, catalog=CAT, member_id=None)
    _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, edited)
    assert (row.check, row.detail) == ("pending", {"reason": "test_pending"})
    assert row.check_path is None
    assert row.effective_since is None
    # The tested version keeps its own verdict; it is not the edited rule's.
    assert (await _row(app_session, tenant, _raw())).check == "checkable"


@pytest.mark.asyncio
async def test_retest_resets_to_pending(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, RecordTest(ok=False, reason="no_example", evidence=[]))
    await _refresh(app_session, tenant, agent_id)
    scheduled: list[Any] = []
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: scheduled.append((a, k)))
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await st.retest(db, agent, "rec", member_id=None, example_id=412)
    assert len(scheduled) == 1
    row = await _row(app_session, tenant, _raw())
    assert (row.check, row.detail) == ("pending", {"reason": "test_pending", "example_id": 412})
    assert row.effective_since is None and row.check_path is None
    # The person's example reaches the test, and survives the re-check.
    tester = _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    assert tester.calls == [("rec", 412)]
    row = await _row(app_session, tenant, _raw())
    assert row.detail == {"reason": "test_pending", "example_id": 412}


@pytest.mark.asyncio
async def test_retest_takes_a_tested_rule_out_of_effect(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, PASS)
    await _refresh(app_session, tenant, agent_id)
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await st.retest(db, agent, "rec", member_id=None)
    row = await _row(app_session, tenant, _raw())
    assert (row.check, row.effective_since, row.check_path) == ("pending", None, None)
    # Passing again takes effect, and is audited, again.
    await _refresh(app_session, tenant, agent_id)
    assert len(await _events(app_session, tenant, st.TOOK_EFFECT)) == 2


@pytest.mark.asyncio
async def test_retest_refuses_a_rule_it_cannot_test(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    plain = {"id": "plain", "scope": {"connection": "odoo"}, "state": "never", "accepted": True}
    tenant, agent_id = await _agent(app_session, [plain])
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        with pytest.raises(LookupError):
            await st.retest(db, agent, "nope", member_id=None)
        with pytest.raises(ValueError):
            await st.retest(db, agent, "plain", member_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("example_id", [True, 4.5, "", "x" * 65, ["412"], {"id": 412}])
async def test_retest_refuses_an_unusable_example_id(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, example_id: Any
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    scheduled: list[Any] = []
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: scheduled.append(a))
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        with pytest.raises(ValueError, match="example_id"):
            await st.retest(db, agent, "rec", member_id=None, example_id=example_id)
    assert scheduled == []
    assert (await _row(app_session, tenant, _raw())).detail == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "indexes",
    [[], [1], [0, 0]],
    ids=["no-evidence", "another-condition", "twice"],
)
async def test_a_pass_that_does_not_cover_the_record_conditions_fails(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, indexes: list[int]
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    evidence = [{**EVIDENCE, "index": i} for i in indexes]
    _tester(monkeypatch, RecordTest(ok=True, reason="ok", evidence=evidence))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _raw())
    assert (row.check, row.detail) == (
        "uncheckable",
        {"reason": "test_failed", "failure": "incomplete"},
    )
    assert row.check_path is None


@pytest.mark.asyncio
async def test_at_most_max_tested_per_refresh(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    rules = [_raw(f"r{i}", value=1000 + i) for i in range(7)]
    tenant, agent_id = await _agent(app_session, rules)
    tester = _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    assert len(tester.calls) == st.MAX_TESTED == 5


@pytest.mark.asyncio
async def test_the_scheduled_job_tests_before_it_writes(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, PASS)
    jobs: list[Any] = []
    monkeypatch.setattr(st, "_spawn", jobs.append)
    st.schedule_refresh(tenant, agent_id)
    [job] = jobs
    await job()
    assert (await _row(app_session, tenant, _raw())).check == "checkable"


@pytest.mark.asyncio
async def test_given_tests_the_refresh_runs_no_test(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    tester = _tester(monkeypatch, PASS)
    async with app_session(tenant) as db:
        await refresh_statuses(db, tenant_id=tenant, agent_id=agent_id, proposals={}, tests={})
    assert tester.calls == []
    assert (await _row(app_session, tenant, _raw())).check == "pending"


@pytest.mark.asyncio
async def test_every_check_sees_the_own_actions_of_both_versions(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    published = _own_action()
    working_match = {"model": "res.partner"}
    working = OwnAction(
        id=own_action_id("odoo", "update_record", working_match),
        label="Kontakt ändern",
        connection="odoo",
        tool="update_record",
        match=working_match,
    )
    tenant, agent_id = await _agent(app_session, [_raw()], own_actions=[published])
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        gs = GuardrailSet.model_validate(
            {"rules": [_raw("other", 7)], "own_actions": [working.model_dump()]}
        )
        agent.guardrails = guardrails_json(gs)
    seen: list[set[str]] = []
    real = st.check_rule

    def _spy(rule: GuardrailRule, catalog: Any, own_actions: Any = ()) -> RuleStatus:
        seen.append({a.id for a in own_actions})
        return real(rule, catalog, own_actions)

    monkeypatch.setattr(st, "check_rule", _spy)
    _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    assert seen
    assert all(ids == {published.id, working.id} for ids in seen)


@pytest.mark.asyncio
async def test_a_stored_stage_not_available_row_is_recomputed(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row stored while own actions could not be checked yet is checked
    again once its own action is there."""
    oa = _own_action()
    raw = {
        "id": "own",
        "scope": {"connection": "odoo", "tool": "update_record", "own_action": oa.id},
        "state": "never",
        "accepted": True,
    }
    tenant, agent_id = await _agent(app_session, [raw], own_actions=[oa])
    async with app_session(tenant) as db:
        row = (await _rows_in(db))[0]
        row.check = "uncheckable"
        row.detail = {"reason": "stage_not_available"}
    _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    found = await _row(app_session, tenant, raw)
    assert found.check == "checkable"
    assert found.detail["how"].startswith("Erkannt am Aufruf 'update_record'")


async def _rows_in(db: Any) -> list[m.AgentGuardrailRuleStatus]:
    return list((await db.execute(select(m.AgentGuardrailRuleStatus))).scalars().all())


@pytest.mark.asyncio
async def test_retest_keeps_the_persons_entity_for_the_test(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a check path whose entity comes from each call: the entity the
    person chose is kept beside the example (not in the rule, so not in its
    hash), reaches the test and survives the re-check."""
    tenant, agent_id = await _agent(app_session, [_raw(**FROM_CALL_CP)])
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await st.retest(db, agent, "rec", member_id=None, example_id=412, entity="account.move")
    row = await _row(app_session, tenant, _raw(**FROM_CALL_CP))
    assert row.detail == {
        "reason": "test_pending",
        "example_id": 412,
        "entity": "account.move",
    }
    tester = _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    assert tester.calls == [("rec", 412)]
    assert tester.entities == ["account.move"]
    row = await _row(app_session, tenant, _raw(**FROM_CALL_CP))
    assert row.detail == {"reason": "test_pending", "example_id": 412, "entity": "account.move"}


@pytest.mark.asyncio
async def test_retest_without_an_entity_passes_none(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await st.retest(db, agent, "rec", member_id=None)
    tester = _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    assert tester.entities == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("entity", ["", "1move", "account move", "a" * 65, 7, True, ["x"]])
async def test_retest_refuses_an_unusable_entity(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch, entity: Any
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    scheduled: list[Any] = []
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: scheduled.append(a))
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        with pytest.raises(st.InvalidEntity):
            await st.retest(db, agent, "rec", member_id=None, entity=entity)
    assert scheduled == []
    assert not issubclass(st.InvalidEntity, st.InvalidExampleId)


#: A rule whose check path takes its entity from each call.
FROM_CALL_CP: dict[str, Any] = {
    "from_call": {"record_id": "record_id", "model": "model"},
    "fixed": {},
    "call_guard": {},
}


def _from_call_raw() -> dict[str, Any]:
    return _raw(**FROM_CALL_CP)


def _passed_on(entity: Any) -> RecordTest:
    return RecordTest(ok=True, reason="ok", evidence=[{**EVIDENCE, "entity": entity}])


async def _retest(
    app_session: AppSessionFactory, tenant: uuid.UUID, agent_id: uuid.UUID, **kw: Any
) -> None:
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        await st.retest(db, agent, "rec", member_id=None, **kw)


@pytest.mark.asyncio
async def test_a_pass_records_the_tested_entity_and_retests_add_to_it(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_from_call_raw()])
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    _tester(monkeypatch, _passed_on("account.move"))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _from_call_raw())
    assert row.check == "checkable"
    assert row.detail["tested_entities"] == ["account.move"]
    assert row.check_path is not None
    assert row.check_path["conditions"][0]["entity"] == "account.move"
    [event] = await _events(app_session, tenant, st.TESTED)
    assert event.resource["conditions"][0]["entity"] == "account.move"

    # A retest on another entity keeps what was tested while it is pending,
    # and adds the new one when it passes.
    await _retest(app_session, tenant, agent_id, example_id=7, entity="sale.order")
    row = await _row(app_session, tenant, _from_call_raw())
    assert row.check == "pending"
    assert row.detail["tested_entities"] == ["account.move"]
    _tester(monkeypatch, _passed_on("sale.order"))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _from_call_raw())
    assert row.check == "checkable"
    assert row.detail["tested_entities"] == ["account.move", "sale.order"]


@pytest.mark.asyncio
async def test_a_fixed_entity_records_no_tested_entities(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    _tester(monkeypatch, _passed_on("account.move"))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _raw())
    assert row.check == "checkable"
    assert "tested_entities" not in row.detail


@pytest.mark.asyncio
async def test_an_edited_rule_starts_its_tested_entities_over(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_from_call_raw()])
    _tester(monkeypatch, _passed_on("account.move"))
    await _refresh(app_session, tenant, agent_id)
    edited = _raw(value=9000, **FROM_CALL_CP)
    async with app_session(tenant) as db:
        agent = await db.get(m.Agent, agent_id)
        assert agent is not None
        agent.guardrails = {**agent.guardrails, "rules": [edited]}
    _tester(monkeypatch, None)
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, edited)
    assert row.check == "pending"
    assert "tested_entities" not in row.detail


@pytest.mark.asyncio
async def test_a_pass_without_an_entity_tests_no_entity(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: a pass that names no usable entity adds none, so at run
    time no call's entity counts as tested."""
    tenant, agent_id = await _agent(app_session, [_from_call_raw()])
    _tester(monkeypatch, _passed_on("1 bad"))
    await _refresh(app_session, tenant, agent_id)
    row = await _row(app_session, tenant, _from_call_raw())
    assert row.detail.get("tested_entities", []) == []


@pytest.mark.asyncio
async def test_retest_stores_no_entity_for_a_fixed_entity(
    app_session: AppSessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, agent_id = await _agent(app_session, [_raw()])
    monkeypatch.setattr(st, "schedule_refresh", lambda *a, **k: None)
    await _retest(app_session, tenant, agent_id, example_id=412, entity="sale.order")
    row = await _row(app_session, tenant, _raw())
    assert row.detail == {"reason": "test_pending", "example_id": 412}
