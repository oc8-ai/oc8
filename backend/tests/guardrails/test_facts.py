"""`oc8.guardrails.facts`: the call values a rule's conditions read, and
whether each field applies to the call at all."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from oc8.guardrails.compare import FieldValue, condition_outcome
from oc8.guardrails.facts import CallFacts, call_facts, field_key
from oc8.guardrails.model import (
    CheckPath,
    FieldRef,
    JsonScalar,
    OwnAction,
    RuleCondition,
    own_action_id,
)

SCHEMA = {"type": "object", "properties": {"to": {"type": "array"}, "subject": {"type": "string"}}}
VALUE_SPEC = {"direct_fields": ["amount_total"]}
ATTRS: list[dict[str, Any]] = [
    {
        "key": "environment",
        "label": "Environment",
        "datatype": "string",
        "tools": ["deploy"],
        "extract": {"field": "env"},
    },
    {
        "key": "customer_type",
        "label": "Customer type",
        "datatype": "string",
        "tools": [],
        "extract": {"field": "customer.type"},
    },
]


def facts(
    refs: list[FieldRef],
    arguments: dict[str, Any],
    *,
    schema: dict[str, Any] | None = SCHEMA,
    tool: str = "mail_send",
    value_spec: dict[str, Any] | None = VALUE_SPEC,
) -> CallFacts:
    return call_facts(
        connection="mail",
        tool=tool,
        tier="outward",
        right="modify",
        arguments=arguments,
        input_schema=schema,
        value_spec=value_spec,
        attribute_specs=ATTRS,
        refs=refs,
    )


def value(f: CallFacts, ref: FieldRef) -> FieldValue:
    return f.values[field_key(ref)]


def test_call_facts_carries_the_call() -> None:
    f = facts([], {})
    assert (f.connection, f.tool, f.tier, f.right) == ("mail", "mail_send", "outward", "modify")


def test_field_key_by_source() -> None:
    assert field_key(FieldRef(source="arg", path="to")) == ("arg", "to")
    assert field_key(FieldRef(source="capa", key="value_eur")) == ("capa", "value_eur")


def test_arg_field_applicable_when_schema_declares_path() -> None:
    to = FieldRef(source="arg", path="to")
    assert value(facts([to], {"to": ["a@b.de"]}), to) == FieldValue(True, True, ["a@b.de"])
    assert value(facts([to], {}), to) == FieldValue(True, False, None)


def test_arg_field_nested_path() -> None:
    ref = FieldRef(source="arg", path="to.0")
    assert value(facts([ref], {"to": ["a@b.de"]}), ref) == FieldValue(True, True, "a@b.de")
    deep = FieldRef(source="arg", path="subject.lang")
    assert value(facts([deep], {"subject": {"lang": "de"}}), deep).value == "de"


def test_arg_field_not_applicable_when_schema_omits_it_and_no_value() -> None:
    ref = FieldRef(source="arg", path="amount")
    assert value(facts([ref], {"to": []}), ref) == FieldValue(False, False, None)


def test_arg_field_applicable_when_schema_unknown() -> None:
    ref = FieldRef(source="arg", path="amount")
    assert value(facts([ref], {}, schema=None), ref) == FieldValue(True, False, None)


def test_arg_field_applicable_when_value_present_though_schema_omits_it() -> None:
    ref = FieldRef(source="arg", path="amount")
    assert value(facts([ref], {"amount": 9000}), ref) == FieldValue(True, True, 9000)


def test_capa_value_eur_uses_extract_value() -> None:
    ref = FieldRef(source="capa", key="value_eur")
    got = value(facts([ref], {"amount_total": "1,200"}, schema=None), ref)
    assert got == FieldValue(True, True, 1200.0)


def test_capa_value_eur_applicable_when_schema_declares_a_value_field() -> None:
    ref = FieldRef(source="capa", key="value_eur")
    schema: dict[str, Any] = {"properties": {"order": {"properties": {"amount_total": {}}}}}
    assert value(facts([ref], {}, schema=schema), ref) == FieldValue(True, False, None)
    assert value(facts([ref], {}), ref) == FieldValue(False, False, None)


def test_capa_value_eur_without_a_value_spec_is_not_applicable() -> None:
    ref = FieldRef(source="capa", key="value_eur")
    assert value(facts([ref], {"amount_total": 5}, value_spec=None), ref).applicable is False


def test_capa_value_eur_line_items_root() -> None:
    ref = FieldRef(source="capa", key="value_eur")
    spec = {"line_items": {"path": ["lines"], "price_field": "p", "qty_field": "q"}}
    schema: dict[str, Any] = {"properties": {"lines": {}}}
    got = value(facts([ref], {"lines": [{"p": 10, "q": 3}]}, schema=schema, value_spec=spec), ref)
    assert got == FieldValue(True, True, 30.0)


def test_capa_attribute_resolves_through_its_extract() -> None:
    ref = FieldRef(source="capa", key="customer_type")
    got = value(facts([ref], {"customer": {"type": "wholesale"}}, schema=None), ref)
    assert got == FieldValue(True, True, "wholesale")


def test_capa_attribute_not_applicable_to_other_tool() -> None:
    ref = FieldRef(source="capa", key="environment")
    assert value(facts([ref], {"env": "prod"}, schema=None), ref).applicable is False
    got = value(facts([ref], {"env": "prod"}, schema=None, tool="deploy"), ref)
    assert got == FieldValue(True, True, "prod")


def test_unknown_capa_key_is_doubt() -> None:
    ref = FieldRef(source="capa", key="nope")
    assert value(facts([ref], {"nope": 1}), ref) == FieldValue(True, False, None)


def test_list_mapping_keeps_unreadable_elements() -> None:
    ref = FieldRef(source="arg", path="to.email")
    got = value(facts([ref], {"to": [{"email": "a@firma.de"}, {"partner_id": 7}]}), ref)
    assert got == FieldValue(True, True, ["a@firma.de", None])


def test_unreadable_recipient_never_loosens() -> None:
    ref = FieldRef(source="arg", path="to.email")
    cond = RuleCondition(field=ref, type="text", op="ends_with", value="@firma.de", then="auto")
    got = value(facts([ref], {"to": [{"email": "a@firma.de"}, {"partner_id": 7}]}), ref)
    assert condition_outcome(cond, got, today=dt.date(2026, 12, 8), loosens=True) != "match"


def test_value_eur_is_rounded_to_cents() -> None:
    ref = FieldRef(source="capa", key="value_eur")
    got = value(facts([ref], {"amount_total": 0.1 + 0.2}, schema=None), ref)
    assert got.value == 0.3


def test_record_field_is_doubt() -> None:
    check_path = CheckPath(
        read_tool="get_record",
        from_call={"record_id": "id"},
        id_arg="record_id",
        response_id="id",
        field="partner_id",
    )
    ref = FieldRef(source="record", check_path=check_path)
    assert value(facts([ref], {}), ref) == FieldValue(True, False, None)


# --- Stage 2: record values and own actions ---------------------------------

INVOICE = CheckPath(
    read_tool="read_record",
    from_call={"record_id": "id", "model": "model"},
    id_arg="record_id",
    call_guard={"model": "account.move"},
    response_id="id",
    field="amount_total",
)
INVOICE_REF = FieldRef(source="record", check_path=INVOICE)


def _odoo(
    arguments: dict[str, Any],
    *,
    record_values: dict[tuple[str, str], FieldValue] | None = None,
    own_actions: list[OwnAction] | None = None,
) -> CallFacts:
    return call_facts(
        connection="odoo",
        tool="call_method",
        tier="write",
        right="modify",
        arguments=arguments,
        input_schema=None,
        value_spec=None,
        attribute_specs=[],
        refs=[INVOICE_REF],
        record_values=record_values or {},
        own_actions=own_actions or (),
    )


def test_record_field_key_is_a_sorted_canonical_dump_without_defaults() -> None:
    key = field_key(INVOICE_REF)
    assert key == (
        "record",
        json.dumps(INVOICE.model_dump(mode="json", exclude_defaults=True), sort_keys=True),
    )
    assert '"fixed"' not in key[1]  # a default is left out
    # The same check path, written in another key order, has the same key.
    again = CheckPath.model_validate(
        dict(reversed(list(INVOICE.model_dump(exclude_defaults=True).items())))
    )
    assert field_key(FieldRef(source="record", check_path=again)) == key
    other = INVOICE.model_copy(update={"field": "amount_untaxed"})
    assert field_key(FieldRef(source="record", check_path=other)) != key


def test_record_field_takes_its_looked_up_value() -> None:
    fv = FieldValue(True, True, 3240.0)
    got = _odoo({"id": 7, "model": "account.move"}, record_values={field_key(INVOICE_REF): fv})
    assert got.values[field_key(INVOICE_REF)] == fv
    not_applicable = FieldValue(False, False, None)
    got = _odoo({}, record_values={field_key(INVOICE_REF): not_applicable})
    assert got.values[field_key(INVOICE_REF)] == not_applicable


def test_record_field_without_a_looked_up_value_is_doubt() -> None:
    got = _odoo({"id": 7, "model": "account.move"})
    assert got.values[field_key(INVOICE_REF)] == FieldValue(True, False, None)


def test_a_record_value_that_is_a_list_or_object_is_doubt() -> None:
    """An Odoo many2one (`[id, "name"]`) or an object is never compared."""
    for raw in ([7, "Kunde"], [3240.0], {"amount": 3240.0}):
        got = _odoo({}, record_values={field_key(INVOICE_REF): FieldValue(True, True, raw)})
        assert got.values[field_key(INVOICE_REF)] == FieldValue(True, False, None)


def test_call_facts_names_the_matching_own_actions() -> None:
    match: dict[str, JsonScalar] = {"model": "sale.order", "method": "action_confirm"}
    confirm = OwnAction(
        id=own_action_id("odoo", "call_method", match),
        label="Angebote bestätigen",
        connection="odoo",
        tool="call_method",
        match=match,
    )
    got = _odoo({**match, "ids": [7]}, own_actions=[confirm])
    assert got.own_actions == frozenset({confirm.id})
    assert _odoo({"model": "sale.order"}, own_actions=[confirm]).own_actions == frozenset()
    assert _odoo(dict(match)).own_actions == frozenset()


def test_own_actions_are_unknown_unless_computed() -> None:
    """Without the set's own actions the call's own actions are unknown
    (None), never "none match": an own-action rule then floors."""
    got = call_facts(
        connection="odoo",
        tool="call_method",
        tier="write",
        right="modify",
        arguments={"model": "sale.order"},
        input_schema=None,
        value_spec=None,
        attribute_specs=[],
        refs=[],
    )
    assert got.own_actions is None
    assert CallFacts("odoo", "call_method", "write", "modify", {}).own_actions is None
    assert _odoo({"model": "sale.order"}, own_actions=[]).own_actions == frozenset()


# --- every recipient of the call --------------------------------------------

RECIPIENTS = FieldRef(source="recipients")
SEND = ("to", "cc", "bcc")


def recipients_of(arguments: dict[str, Any], fields: tuple[str, ...] | None = SEND) -> FieldValue:
    f = call_facts(
        connection="mail",
        tool="mail_send",
        tier="outward",
        right="modify",
        arguments=arguments,
        input_schema=SCHEMA,
        value_spec=None,
        attribute_specs=(),
        refs=[RECIPIENTS],
        recipient_fields=fields,
    )
    return value(f, RECIPIENTS)


def test_field_key_of_the_recipients() -> None:
    assert field_key(RECIPIENTS) == ("recipients", "")


def test_field_key_of_an_unshaped_ref_is_doubt_never_an_assert() -> None:
    """A ref that bypassed validation still gets a key of its own: it never
    takes another field's value and resolves to doubt."""
    broken = FieldRef.model_construct(source="record", check_path=None)
    assert field_key(broken) == ("unknown", "record")
    f = facts([broken], {"to": "a@x.de"})
    assert f.values[("unknown", "record")] == FieldValue(True, False, None)


def test_call_facts_always_reads_the_recipients() -> None:
    f = facts([], {"to": "a@x.de"})
    assert f.recipients is not None
    assert f.recipients.domains == {"x.de"}
    assert f.recipient_fields is None
    assert facts([], {"subject": "hi"}).recipients is None


def test_the_recipients_field_value_is_the_sorted_domains() -> None:
    args = {"to": "Anna <a@Partner.de>, b@kunde.de", "cc": ["c@partner.de"]}
    assert recipients_of(args) == FieldValue(True, True, ["kunde.de", "partner.de"])


def test_unclear_recipients_are_doubt() -> None:
    for args in (
        {"to": "a+tag@x.de"},
        {"to": "not an address"},
        {"to": 5},
        {"to": ""},
        {"subject": "no recipient"},
        {"to": "a@x.de", "message": {"ccRecipients": ["b@y.de"]}},
        {"to": "a@x.de", "replyTo": "b@y.de"},
    ):
        assert recipients_of(args) == FieldValue(True, False, None), args


def test_arguments_deeper_than_the_bound_are_doubt() -> None:
    deep: dict[str, Any] = {"leaf": "x"}
    for _ in range(12):
        deep = {"n": deep}
    assert recipients_of({"to": "a@x.de", "body": deep}) == FieldValue(True, False, None)


def test_an_undeclared_tool_is_doubt() -> None:
    """Without the capa's declared paths no reading is trusted: doubt, so
    a loosening domain condition never loosens and a tightening one holds,
    whatever the schema says."""
    for schema in (SCHEMA, {"type": "object", "properties": {"subject": {}}}, None):
        f = call_facts(
            connection="mail",
            tool="mail_send",
            tier="outward",
            right="modify",
            arguments={"to": "a@x.de"},
            input_schema=schema,
            value_spec=None,
            attribute_specs=(),
            refs=[RECIPIENTS],
        )
        assert value(f, RECIPIENTS) == FieldValue(True, False, None), schema


def test_a_tool_declared_without_recipients_does_not_apply() -> None:
    assert recipients_of({"query": "from:x@evil.de"}, ()) == FieldValue(False, False, None)


def test_recipients_carry_domains_only() -> None:
    f = facts([RECIPIENTS], {"to": "Anna Beispiel <anna@partner.de>", "subject": "Geheim"})
    dumped = repr(f)
    assert "anna" not in dumped.lower() and "Geheim" not in dumped


def test_an_undeclared_read_does_not_apply() -> None:
    """A read reaches nobody; anything that can send (an unclassified tool
    resolves to a write) stays doubt when undeclared."""
    for right, expected in (
        ("read", FieldValue(False, False, None)),
        ("modify", FieldValue(True, False, None)),
        ("write", FieldValue(True, False, None)),
    ):
        f = call_facts(
            connection="mail",
            tool="mail_search",
            tier="read" if right == "read" else "write",
            right=right,
            arguments={"query": "from:x@evil.de"},
            input_schema=None,
            value_spec=None,
            attribute_specs=(),
            refs=[RECIPIENTS],
        )
        assert value(f, RECIPIENTS) == expected, right
