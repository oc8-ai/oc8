"""Where a record field comes from (`record_source`): a capa's
`record_lookup` seam, the check path it proposes, the schema's field list,
the setup sample (field names and types, never a value), the one chosen
field's value, and the real-example test of a check path."""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

import pytest

from oc8 import models as m
from oc8.guardrails import record_source as rs
from oc8.guardrails.catalog import ActionEntry, ConnectionActions
from oc8.guardrails.model import CheckPath, GuardrailRule
from oc8.guardrails.record_source import (
    RecordLookupSpec,
    RecordValue,
    SampleField,
    lookup_spec,
    probe_check_path,
    proposed_check_path,
    record_field_options,
    record_value,
    sample_fields,
    seam_problem,
)
from oc8.guardrails.setup_read import SetupReadFailed, SetupReadRefused

SEAM: dict[str, Any] = {
    "read_tool": "get_record",
    "entity_arg": "model",
    "id_arg": "record_id",
    "fields_arg": "fields",
    "response_id": "record.id",
    "record_path": "record",
    "example_tool": "search_records",
    "example_args": {"model": "{entity}", "limit": 1, "fields": ["id"]},
    "example_id": "records.0.id",
}
SPEC = RecordLookupSpec.model_validate(SEAM)
#: The session: every read in these tests is faked.
DB: Any = object()
FOCUS: dict[str, Any] = {"entity_field": "model", "id_fields": ["id", "record_id"]}
UPDATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "model": {"type": "string"},
        "record_id": {"type": "integer"},
        "values": {"type": "object"},
    },
}

SECRET_RECORD = {
    "record": {
        "id": 412,
        "amount_total": 3240.0,
        "partner_id": [9, "SECRET-PARTNER"],
        "ref": "INTERN-77",
    }
}


def odoo_config() -> dict[str, Any]:
    return {"command": "uv", "record_lookup": dict(SEAM)}


def _cp(field: str = "record.amount_total", **more: Any) -> CheckPath:
    raw: dict[str, Any] = {
        "read_tool": "get_record",
        "from_call": {"record_id": "record_id"},
        "id_arg": "record_id",
        "fixed": {"model": "account.move", "fields": ["amount_total"]},
        "call_guard": {"model": "account.move"},
        "response_id": "record.id",
        "field": field,
    }
    return CheckPath.model_validate({**raw, **more})


def _entry(
    *, capa: bool = True, spec: RecordLookupSpec | None = SPEC, schema: Any = UPDATE_SCHEMA
) -> ConnectionActions:
    def action(tool: str, tier: Any, right: str) -> ActionEntry:
        kind: Any = {"read": "read", "write": "write"}[tier]
        return ActionEntry(
            tool=tool, label=tool, kind=kind, tier=tier, right=right, fields=(), input_schema=schema
        )

    return ConnectionActions(
        connection="odoo",
        label="Odoo",
        actions=(
            action("get_record", "read", "read"),
            action("search_records", "read", "read"),
            action("update_record", "write", "modify"),
        ),
        connection_fields=(),
        schema_known=True,
        capa=capa,
        record_lookup=spec,
        focus_spec=dict(FOCUS),
    )


def _agent() -> m.Agent:
    return m.Agent(id=uuid.uuid4(), tenant_id=uuid.uuid4(), name="Bea", is_tenant_assistant=False)


#: The person a setup read is made for.
READER = uuid.uuid4()


class _Reads:
    """A fake `setup_read`: answers by tool, records every call."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self,
        db: Any,
        agent: Any,
        *,
        member_id: uuid.UUID | None,
        connection: str,
        tool: str,
        arguments: dict[str, Any],
        field_names_only: bool = False,
    ) -> str:
        assert member_id == READER
        self.calls.append((tool, dict(arguments)))
        answer = self.answers[tool]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)


@pytest.fixture
def entry(monkeypatch: pytest.MonkeyPatch) -> list[ConnectionActions | None]:
    box: list[ConnectionActions | None] = [_entry()]

    async def fake(db: Any, agent: Any, connection: str) -> ConnectionActions | None:
        return box[0]

    monkeypatch.setattr(rs, "_connection_entry", fake)
    return box


def _reads(monkeypatch: pytest.MonkeyPatch, **answers: Any) -> _Reads:
    fake = _Reads(answers)
    monkeypatch.setattr(rs, "setup_read", fake)
    return fake


# -- the seam -------------------------------------------------------------------------


def test_odoo_seam_parses() -> None:
    spec = lookup_spec(odoo_config())
    assert spec is not None
    assert spec.read_tool == "get_record" and spec.record_path == "record"


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"record_lookup": "get_record"},
        {"record_lookup": {"read_tool": "get_record"}},
        # The id must be in the record object the fields are read from.
        {"record_lookup": {**SEAM, "response_id": "meta.id"}},
        {"record_lookup": {**SEAM, "read_tool": ""}},
    ],
)
def test_an_invalid_or_missing_seam_is_ignored(config: dict[str, Any]) -> None:
    assert lookup_spec(config) is None


def test_the_seam_has_no_example_label() -> None:
    """D1: the example is shown by its id only, so the seam names none."""
    assert "example_label" not in RecordLookupSpec.model_fields
    assert lookup_spec({"record_lookup": {**SEAM, "example_label": "x"}}) is not None


# -- the proposed check path ----------------------------------------------------------


def test_proposed_path_reads_the_calls_own_entity() -> None:
    cp = proposed_check_path(
        SPEC, FOCUS, acting_schema=UPDATE_SCHEMA, entity=None, field="amount_total"
    )
    assert cp is not None
    assert cp.from_call == {"record_id": "record_id", "model": "model"}
    assert cp.field == "record.amount_total"
    assert cp.fixed == {"fields": ["amount_total"]} and cp.call_guard == {}
    assert (cp.read_tool, cp.id_arg, cp.response_id) == ("get_record", "record_id", "record.id")
    assert seam_problem(_entry(), cp) is None


def test_proposed_path_with_fixed_entity_guards_the_call() -> None:
    cp = proposed_check_path(
        SPEC, FOCUS, acting_schema=UPDATE_SCHEMA, entity="account.move", field="amount_total"
    )
    assert cp is not None
    assert cp.fixed["model"] == "account.move" and cp.call_guard == {"model": "account.move"}
    assert seam_problem(_entry(), cp) is None
    assert cp.from_call == {"record_id": "record_id"}


def test_no_id_field_in_acting_schema_gives_none() -> None:
    schema = {"type": "object", "properties": {"model": {}, "values": {}}}
    assert (
        proposed_check_path(SPEC, FOCUS, acting_schema=schema, entity=None, field="amount_total")
        is None
    )
    assert (
        proposed_check_path(SPEC, FOCUS, acting_schema=None, entity=None, field="amount_total")
        is None
    )


def test_no_entity_field_in_acting_schema_gives_none() -> None:
    """Without the entity on the call the read could not be paired with it."""
    schema = {"type": "object", "properties": {"record_id": {}, "values": {}}}
    for entity in (None, "account.move"):
        assert (
            proposed_check_path(SPEC, FOCUS, acting_schema=schema, entity=entity, field="x") is None
        )


# -- the seam's pairing ---------------------------------------------------------------


def test_a_generic_connection_has_no_seam_problem() -> None:
    cp = _cp(read_tool="read_anything")
    assert seam_problem(_entry(capa=False, spec=None), cp) is None


def test_a_capa_connection_reads_only_with_its_declared_tool() -> None:
    assert seam_problem(_entry(), _cp()) is None
    assert seam_problem(_entry(), _cp(read_tool="search_records")) == (
        "read_tool_not_declared",
        {"read_tool": "search_records"},
    )
    assert seam_problem(_entry(spec=None), _cp()) == (
        "read_tool_not_declared",
        {"read_tool": "get_record"},
    )


def test_a_capa_check_path_keeps_the_seams_id() -> None:
    cp = _cp(response_id="record.partner_id", field="record.amount_total")
    assert seam_problem(_entry(), cp) == ("check_path_not_declared", {})


@pytest.mark.parametrize(
    "more",
    [
        # A fixed entity without the guard on the call's own entity field.
        {"call_guard": {}},
        {"call_guard": {"model": "res.partner"}},
        # The entity taken from another argument than the call's entity.
        {
            "fixed": {"fields": ["amount_total"]},
            "call_guard": {},
            "from_call": {"record_id": "record_id", "model": "values.model"},
        },
        # No entity at all: the read would not be the call's record.
        {"fixed": {"fields": ["amount_total"]}, "call_guard": {}},
    ],
)
def test_the_read_entity_is_paired_with_the_calls(more: dict[str, Any]) -> None:
    assert seam_problem(_entry(), _cp(**more)) == ("check_path_unguarded", {"argument": "model"})


@pytest.mark.parametrize(
    "more",
    [
        # The id from another argument than the call's own record id.
        {"from_call": {"record_id": "values.partner_id"}},
        {"from_call": {"record_id": "model"}},
        # A read argument the seam does not declare.
        {"from_call": {"record_id": "record_id", "context": "values"}},
        {"fixed": {"model": "account.move", "fields": ["amount_total"], "limit": 1}},
    ],
)
def test_a_capa_check_path_reads_the_calls_own_record(more: dict[str, Any]) -> None:
    """With `record_id` from `values.partner_id`, oc8 would read record 9
    for a call on record 5."""
    assert seam_problem(_entry(), _cp(**more)) == ("check_path_not_declared", {})


def test_the_pairing_uses_the_acting_entity_field_by_name() -> None:
    """A read on `model` for a call naming its entity in `res_model`: the
    guard must sit on `res_model`, whatever the read argument is called."""
    entry = dataclasses.replace(
        _entry(), focus_spec={"entity_field": "res_model", "id_fields": ["res_id"]}
    )
    unguarded = _cp(call_guard={"model": "account.move"}, from_call={"record_id": "res_id"})
    assert seam_problem(entry, unguarded) == ("check_path_unguarded", {"argument": "model"})
    guarded = _cp(call_guard={"res_model": "account.move"}, from_call={"record_id": "res_id"})
    assert seam_problem(entry, guarded) is None


# -- the schema's field list ----------------------------------------------------------


SCHEMA_SEAM = RecordLookupSpec.model_validate(
    {**SEAM, "schema_resource": "fake://{entity}/fields", "schema_path": "fields"}
)


async def test_field_options_from_odoo_schema(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    entry[0] = _entry(spec=SCHEMA_SEAM)
    uris: list[str] = []

    async def resource(db: Any, agent: Any, *, connection: str, uri: str) -> str:
        uris.append(uri)
        return json.dumps(
            {
                "fields": {
                    "amount_total": {"string": "Gesamtbetrag", "type": "monetary"},
                    "partner_id": {"string": "Partner", "type": "many2one"},
                    "state": {"string": "Status", "type": "selection"},
                }
            }
        )

    monkeypatch.setattr(rs, "setup_read_resource", resource)
    options = await record_field_options(
        DB, _agent(), connection="odoo", tool="update_record", entity="account.move"
    )
    assert uris == ["fake://account.move/fields"]
    got = {o.label: o.type for o in options}
    assert got == {"Gesamtbetrag": "number", "Status": "choice"}
    total = next(o for o in options if o.label == "Gesamtbetrag")
    assert total.ref.source == "record" and total.ref.check_path is not None
    assert total.ref.check_path.field == "record.amount_total"
    assert total.ref.check_path.call_guard == {"model": "account.move"}
    assert "gt" in total.ops
    # A monetary field is money; the browser shows its value in euros.
    assert total.money is True
    assert next(o for o in options if o.label == "Status").money is False


async def test_field_options_read_says_how_the_read_went(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    """The audit logs the real outcome, never `ok` for a swallowed
    failure."""
    answer: list[Any] = []

    async def resource(*_a: Any, uri: str, **_k: Any) -> str:
        if isinstance(answer[0], Exception):
            raise answer[0]
        return str(answer[0])

    monkeypatch.setattr(rs, "setup_read_resource", resource)

    async def read(entity: str | None = "account.move") -> rs.FieldOptionsRead:
        return await rs.field_options_read(
            DB, _agent(), connection="odoo", tool="update_record", entity=entity
        )

    entry[0] = _entry(spec=SPEC)  # no schema resource
    got = await read()
    assert (got.outcome, got.resource, got.options) == ("no_schema_resource", None, [])
    entry[0] = _entry(spec=SCHEMA_SEAM)
    got = await read(None)
    assert (got.outcome, got.resource) == ("entity_required", None)
    got = await rs.field_options_read(
        DB, _agent(), connection="odoo", tool="nope", entity="account.move"
    )
    assert got.outcome == "unknown_tool"
    for raised, outcome in (
        (SetupReadRefused("r"), "read_not_allowed"),
        (SetupReadFailed("timeout"), "read_failed"),
        ("not json", "unparseable"),
        (json.dumps({"fields": []}), "unusable"),
    ):
        answer[:] = [raised]
        got = await read()
        assert (got.outcome, got.options) == (outcome, [])
        assert got.resource == "fake://account.move/fields"
    answer[:] = [json.dumps({"fields": {"amount_total": {"string": "T", "type": "float"}}})]
    got = await read()
    assert got.outcome == "ok" and [o.label for o in got.options] == ["T"]


async def test_field_options_without_a_schema_seam_are_empty(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    async def resource(*_a: Any, **_k: Any) -> str:
        raise AssertionError("no resource is read without a schema seam")

    monkeypatch.setattr(rs, "setup_read_resource", resource)
    for spec in (SPEC, None):
        entry[0] = _entry(spec=spec)
        assert (
            await record_field_options(
                DB, _agent(), connection="odoo", tool="update_record", entity="x"
            )
            == []
        )


async def test_field_options_from_an_unreadable_schema_are_empty(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    entry[0] = _entry(spec=SCHEMA_SEAM)

    async def resource(*_a: Any, **_k: Any) -> str:
        return "Field Definitions: account.move\n amount_total: Total"

    monkeypatch.setattr(rs, "setup_read_resource", resource)
    assert (
        await record_field_options(
            DB, _agent(), connection="odoo", tool="update_record", entity="account.move"
        )
        == []
    )


# -- the setup sample: field names and types only --------------------------------------


async def test_sample_fields_flatten_the_response(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": 3240.0}})
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert SampleField("record.amount_total", "number") in out
    assert SampleField("record.id", "number") in out
    # Without the seam's field list: the system answers with its defaults,
    # not only the field the check path compares.
    assert reads.calls == [("get_record", {"model": "account.move", "record_id": 412})]


async def test_sample_fields_types_and_lists(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(
        monkeypatch,
        get_record={
            "record": {
                "id": 412,
                "done": True,
                "date": "2026-12-01 10:00:00",
                "ref": "x",
                "partner_id": [9, "SECRET"],
                "lines": [{"p": 1}, {"p": 2}],
                "empty": None,
            }
        },
    )
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert {f.path: f.type for f in out} == {
        "record.id": "number",
        "record.done": "boolean",
        "record.date": "date",
        "record.ref": "text",
        "record.partner_id.0": "number",
        "record.lines.0.p": "number",
        "record.empty": "text",
    }


async def test_sample_fields_carry_no_values(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record=SECRET_RECORD)
    out = repr(
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    )
    assert "3240" not in out and "SECRET-PARTNER" not in out and "INTERN-77" not in out
    assert "412" not in out
    assert {f.name for f in dataclasses.fields(SampleField)} == {"path", "type"}


async def test_sample_fields_drop_keys_that_are_data(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(
        monkeypatch,
        get_record={
            "record": {
                "id": 412,
                "analytic_distribution": {"12": 100.0},
                "x": {"max@acme.de": 1},
                "amount_total": 3240.0,
            }
        },
    )
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    text = repr(out)
    assert "12" not in text and "max@acme.de" not in text and "100" not in text
    assert "analytic_distribution" not in text and "record.x" not in text
    assert {f.path for f in out} == {"record.id", "record.amount_total"}


async def test_a_bare_false_on_a_capa_connection_has_no_type(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    """An empty Odoo field is `False`: not a yes/no field."""
    _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": False, "ok": True}})
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert {f.path: f.type for f in out} == {
        "record.id": "number",
        "record.amount_total": None,
        "record.ok": "boolean",
    }
    entry[0] = _entry(capa=False, spec=None)
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert SampleField("record.amount_total", "boolean") in out


async def test_sample_fields_cap(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    record: dict[str, Any] = {"id": 412, **{f"f{i}": i for i in range(1000)}}
    _reads(monkeypatch, get_record={"record": record})
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert len(out) == rs.MAX_SAMPLE_FIELDS == 200


async def test_sample_fields_stop_at_the_depth(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    deep: Any = 1
    for _ in range(10):
        deep = {"d": deep}
    _reads(monkeypatch, get_record={"record": {"id": 412, "deep": deep}})
    out = await sample_fields(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert all(len(f.path.split(".")) <= rs.MAX_SAMPLE_DEPTH for f in out)


async def test_sample_fields_of_another_record_are_refused(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record={"record": {"id": 99, "amount_total": 1.0}})
    with pytest.raises(rs.RecordUnusable) as info:
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    assert info.value.reason == "id_mismatch"


async def test_an_unparseable_sample_does_not_carry_the_response(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record="SECRET-PARTNER is not JSON")
    with pytest.raises(rs.RecordUnusable) as info:
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    assert info.value.reason == "unparseable"
    assert "SECRET" not in repr(info.value) and info.value.__cause__ is None
    assert info.value.__context__ is None or "SECRET" not in repr(info.value.__context__)


# -- the chosen field's value ---------------------------------------------------------


async def test_record_value_returns_only_the_chosen_field(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record=SECRET_RECORD)
    got = await record_value(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    assert got == RecordValue("record.amount_total", "number", 3240.0)
    assert "SECRET-PARTNER" not in repr(got) and "INTERN-77" not in repr(got)


async def test_record_value_of_another_record_is_refused_like_the_sample(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record={"record": {"id": 99, "amount_total": 1.0}})
    with pytest.raises(rs.RecordUnusable) as value:
        await record_value(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    with pytest.raises(rs.RecordUnusable) as sample:
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    assert value.value.reason == sample.value.reason == "id_mismatch"


async def test_record_value_of_unparseable_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record="Record 412: amount 3240")
    with pytest.raises(rs.RecordUnusable) as found:
        await record_value(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    assert found.value.reason == "unparseable"
    assert "3240" not in str(found.value)


async def test_record_value_of_an_empty_odoo_field_is_none(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": False}})
    got = await record_value(
        DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
    )
    # Doubt has no type: an empty Odoo field says nothing of what it holds.
    assert (got.value, got.type) == (None, None)
    flag = await record_value(
        DB,
        _agent(),
        connection="odoo",
        check_path=_cp(),
        example_id=412,
        member_id=READER,
        boolean=True,
    )
    assert (flag.value, flag.type) == (False, "boolean")


async def test_without_a_catalog_entry_nothing_is_read(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    entry[0] = None
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    with pytest.raises(SetupReadRefused):
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    with pytest.raises(SetupReadRefused):
        await record_value(
            DB, _agent(), connection="odoo", check_path=_cp(), example_id=412, member_id=READER
        )
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "refused")
    assert reads.calls == []


async def test_record_value_needs_a_field(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    cp = _cp().model_copy(update={"field": ""})
    with pytest.raises(ValueError):
        await record_value(
            DB, _agent(), connection="odoo", check_path=cp, example_id=412, member_id=READER
        )
    assert reads.calls == []


async def test_sample_and_value_refuse_an_undeclared_read_tool(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, search_records={"records": []})
    cp = _cp(read_tool="search_records")
    with pytest.raises(SetupReadRefused):
        await sample_fields(
            DB, _agent(), connection="odoo", check_path=cp, example_id=412, member_id=READER
        )
    with pytest.raises(SetupReadRefused):
        await record_value(
            DB, _agent(), connection="odoo", check_path=cp, example_id=412, member_id=READER
        )
    assert reads.calls == []


@pytest.mark.parametrize("example_id", [True, False, "", "x" * 65, 1.5, 2**63, -(2**63)])
async def test_an_unusable_example_id_is_refused(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None], example_id: Any
) -> None:
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    with pytest.raises(ValueError):
        await sample_fields(
            DB,
            _agent(),
            connection="odoo",
            check_path=_cp(),
            example_id=example_id,
            member_id=READER,
        )
    assert reads.calls == []


# -- the real-example test ------------------------------------------------------------


def _rule(*conditions: dict[str, Any]) -> GuardrailRule:
    return GuardrailRule.model_validate(
        {
            "id": "rec",
            "scope": {"connection": "odoo", "tool": "update_record"},
            "state": "auto",
            "conditions": list(conditions),
            "accepted": True,
        }
    )


def _cond(
    cp: CheckPath | None = None, *, kind: str = "number", value: Any = 5000
) -> dict[str, Any]:
    op = {"number": "gt", "text": "eq", "boolean": "eq", "date": "within_days"}[kind]
    return {
        "field": {"source": "record", "check_path": (cp or _cp()).model_dump(mode="json")},
        "type": kind,
        "op": op,
        "value": value,
        "then": "approval",
    }


ARG_COND = {
    "field": {"source": "arg", "path": "values.name"},
    "type": "text",
    "op": "eq",
    "value": "x",
}


async def test_probe_check_path_uses_the_seams_example_by_id_only(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(
        monkeypatch,
        search_records={"records": [{"id": 412, "display_name": "RE-2026-0412"}]},
        get_record=SECRET_RECORD,
    )
    test = await probe_check_path(
        DB, _agent(), _rule(ARG_COND, _cond()), example_id=None, member_id=READER
    )
    assert test is not None and test.ok, test
    assert reads.calls[0] == (
        "search_records",
        {"model": "account.move", "limit": 1, "fields": ["id"]},
    )
    [item] = test.evidence
    assert set(item) == {"index", "read_tool", "example_id", "entity", "value", "tested_at"}
    assert item["entity"] == "account.move"
    assert (item["index"], item["read_tool"], item["example_id"], item["value"]) == (
        1,
        "get_record",
        412,
        3240.0,
    )
    flat = repr(test)
    assert "RE-2026-0412" not in flat and "SECRET" not in flat and "INTERN" not in flat


async def test_probe_check_path_uses_the_persons_example(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, get_record={"record": {"id": "77", "amount_total": 10}})
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id="77", member_id=READER)
    assert test is not None and test.ok
    assert [tool for tool, _ in reads.calls] == ["get_record"]
    assert reads.calls[0][1]["record_id"] == "77"
    assert test.evidence[0]["example_id"] == "77"


async def test_probe_check_path_covers_every_record_condition(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(
        monkeypatch,
        search_records={"records": [{"id": 412}]},
        get_record={"record": {"id": 412, "amount_total": 3240.0, "ref": "A" * 100}},
    )
    rule = _rule(_cond(), ARG_COND, _cond(_cp("record.ref"), kind="text", value="x"))
    test = await probe_check_path(DB, _agent(), rule, example_id=None, member_id=READER)
    assert test is not None and test.ok
    assert [e["index"] for e in test.evidence] == [0, 2]


async def test_test_check_path_type_mismatch_fails(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": "abc"}})
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason, test.evidence) == (False, "type", [])


async def test_test_check_path_no_example(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, search_records={"records": []}, get_record=SECRET_RECORD)
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=None, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "no_example")


async def test_without_a_seam_example_the_person_must_name_one(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    entry[0] = _entry(capa=False, spec=None)
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=None, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "no_example")
    assert reads.calls == []


async def test_an_entity_from_the_call_has_no_default_example(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    """The entity comes from each call, so no example can be read for it."""
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    cp = _cp(
        from_call={"record_id": "record_id", "model": "model"},
        fixed={"fields": ["amount_total"]},
        call_guard={},
    )
    test = await probe_check_path(DB, _agent(), _rule(_cond(cp)), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "entity_from_call")
    assert reads.calls == []


async def test_an_entity_from_the_call_in_a_later_condition_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    """Every condition is checked for an entity from the call before any
    read: a first condition with a fixed entity is not read either."""
    reads = _reads(monkeypatch, search_records={"records": [{"id": 412}]}, get_record=SECRET_RECORD)
    from_call = _cp(
        from_call={"record_id": "record_id", "model": "model"},
        fixed={"fields": ["amount_total"]},
        call_guard={},
    )
    rule = _rule(_cond(), _cond(from_call))
    for example in (None, 412):
        test = await probe_check_path(DB, _agent(), rule, example_id=example, member_id=READER)
        assert test is not None and (test.ok, test.reason) == (False, "entity_from_call")
    assert reads.calls == []


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        ({"record": {"id": 412}}, "missing"),
        ({"record": {"id": 412, "amount_total": False}}, "missing"),
        ({"record": {"id": 413, "amount_total": 1.0}}, "id_mismatch"),
        ({"record": {"id": 412, "amount_total": [1, 2]}}, "ambiguous"),
    ],
)
async def test_structural_failures(
    monkeypatch: pytest.MonkeyPatch,
    entry: list[ConnectionActions | None],
    record: Any,
    reason: str,
) -> None:
    _reads(monkeypatch, get_record=record)
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, reason)


async def test_a_boolean_condition_reads_false_as_a_value(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record={"record": {"id": 412, "done": False}})
    rule = _rule(_cond(_cp("record.done"), kind="boolean", value=True))
    test = await probe_check_path(DB, _agent(), rule, example_id=412, member_id=READER)
    assert test is not None and test.ok and test.evidence[0]["value"] is False


async def test_a_refused_read_fails_and_a_failed_read_waits(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    _reads(monkeypatch, get_record=SetupReadRefused("get_record"))
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "refused")
    _reads(monkeypatch, get_record=SetupReadRefused("odoo", reason="personal_login"))
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "personal_login")
    _reads(monkeypatch, get_record=SetupReadFailed("timeout"))
    assert (
        await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
        is None
    )
    _reads(monkeypatch, get_record="not json")
    assert (
        await probe_check_path(DB, _agent(), _rule(_cond()), example_id=412, member_id=READER)
        is None
    )


async def test_an_undeclared_read_tool_is_refused_without_a_read(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, search_records={"records": [{"id": 412}]})
    rule = _rule(_cond(_cp(read_tool="search_records")))
    test = await probe_check_path(DB, _agent(), rule, example_id=412, member_id=READER)
    assert test is not None and (test.ok, test.reason) == (False, "refused")
    assert reads.calls == []


async def test_an_example_id_longer_than_the_evidence_keeps_is_no_example(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    long_id = "R" * 80
    _reads(
        monkeypatch,
        search_records={"records": [{"id": long_id}]},
        get_record={"record": {"id": long_id, "amount_total": 1.0}},
    )
    test = await probe_check_path(DB, _agent(), _rule(_cond()), example_id=None, member_id=READER)
    # An example id longer than an evidence id is no usable example.
    assert test is not None and (test.ok, test.reason) == (False, "no_example")


def test_the_status_refresh_tests_with_probe_check_path() -> None:
    from oc8.guardrails import status

    assert status._tester is rs.probe_check_path


async def test_a_capa_connection_pairs_with_the_manifests_focus_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row's `focus_spec` is copied at install and may be stale or
    edited; a capa connection pairs with what its manifest declares."""
    from oc8.agent import mcp_pool
    from oc8.capas import discovery
    from oc8.guardrails import catalog

    row = m.McpConnection(
        id=uuid.uuid4(),
        name="odoo",
        scopes={},
        config={
            "_plugin_name": "odoo_mcp",
            "_connection_key": "primary",
            "focus_spec": {"entity_field": "values", "id_fields": ["values"]},
        },
    )

    async def manifest_row(*_a: Any) -> m.McpConnection:
        return row

    class _Manifest:
        name = "Odoo"
        scopes = {"read": ["get_record"], "modify": ["update_record"]}
        tool_labels: dict[str, Any] = {}
        guardrail_attributes: list[Any] = []
        selbststaendig_suggestions: list[Any] = []
        config = {"record_lookup": dict(SEAM), "focus_spec": dict(FOCUS)}

    monkeypatch.setattr(catalog, "_manifest_row", manifest_row)
    monkeypatch.setattr(discovery, "resolve_tool_pack_connection", lambda *_a: _Manifest())
    monkeypatch.setattr(mcp_pool, "warm_tools", lambda _id: None)
    [found] = await catalog.action_catalog(DB, tenant_id=uuid.uuid4(), connections=["odoo"])
    assert found.capa and found.record_lookup == SPEC
    assert found.focus_spec == FOCUS
    assert seam_problem(found, _cp()) is None
    assert seam_problem(found, _cp(from_call={"record_id": "values"})) == (
        "check_path_not_declared",
        {},
    )


# -- the base check path the picker reads with --------------------------------------


@pytest.mark.parametrize("field", ["record..amount_total", "record.amount_total.", "record."])
def test_base_check_path_refuses_empty_field_segments(field: str) -> None:
    from oc8.guardrails.record_source import NoCheckPath, base_check_path

    with pytest.raises(NoCheckPath) as found:
        base_check_path(_entry(), "update_record", entity="account.move", field=field)
    assert found.value.reason == "invalid_field"


def test_base_check_path_keeps_a_nested_field() -> None:
    from oc8.guardrails.record_source import base_check_path

    cp = base_check_path(
        _entry(), "update_record", entity="account.move", field="record.partner_id.0"
    )
    assert cp.field == "record.partner_id.0"
    assert cp.fixed == {"model": "account.move", "fields": ["partner_id"]}


#: A check path whose entity comes from each call (Odoo `update_record`'s
#: `model`).
FROM_CALL: dict[str, Any] = {
    "from_call": {"record_id": "record_id", "model": "model"},
    "fixed": {"fields": ["amount_total"]},
    "call_guard": {},
}


async def test_a_chosen_entity_tests_an_entity_from_the_call(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    """The person's entity picks the example: it goes into the read exactly
    as the call would put it, and the seam still declares that read."""
    reads = _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": 3240.0}})
    cp = _cp(**FROM_CALL)
    assert entry[0] is not None and seam_problem(entry[0], cp) is None
    test = await probe_check_path(
        DB, _agent(), _rule(_cond(cp)), example_id=412, member_id=READER, entity="account.move"
    )
    assert test is not None and test.ok, test
    assert reads.calls == [
        ("get_record", {"fields": ["amount_total"], "record_id": 412, "model": "account.move"})
    ]


async def test_a_chosen_entity_without_an_example_reads_the_seams_example(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(
        monkeypatch,
        search_records={"records": [{"id": 9}]},
        get_record={"record": {"id": 9, "amount_total": 1.0}},
    )
    test = await probe_check_path(
        DB,
        _agent(),
        _rule(_cond(_cp(**FROM_CALL))),
        example_id=None,
        member_id=READER,
        entity="sale.order",
    )
    assert test is not None and test.ok, test
    assert reads.calls[0] == (
        "search_records",
        {"model": "sale.order", "limit": 1, "fields": ["id"]},
    )
    assert reads.calls[1][1]["model"] == "sale.order"


async def test_a_chosen_entity_does_not_change_a_fixed_entity(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None]
) -> None:
    reads = _reads(monkeypatch, get_record={"record": {"id": 412, "amount_total": 1.0}})
    test = await probe_check_path(
        DB, _agent(), _rule(_cond()), example_id=412, member_id=READER, entity="sale.order"
    )
    assert test is not None and test.ok
    assert reads.calls[0][1]["model"] == "account.move"


@pytest.mark.parametrize("entity", [None, "", "1bad", "a b", 7])
async def test_without_a_usable_entity_it_stays_entity_from_call(
    monkeypatch: pytest.MonkeyPatch, entry: list[ConnectionActions | None], entity: Any
) -> None:
    reads = _reads(monkeypatch, get_record=SECRET_RECORD)
    test = await probe_check_path(
        DB,
        _agent(),
        _rule(_cond(_cp(**FROM_CALL))),
        example_id=412,
        member_id=READER,
        entity=entity,
    )
    assert test is not None and (test.ok, test.reason) == (False, "entity_from_call")
    assert reads.calls == []
