"""The action catalog ("Was darf er?" rows), the admin's locked rows and the
save checks that read them."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from oc8 import models as m
from oc8.guardrails.catalog import (
    RECIPIENTS_FIELD,
    RECIPIENTS_LABEL,
    VALUE_EUR_LABEL,
    AdminRow,
    admin_frame_of,
    admin_rows,
    admin_rule_ids,
    build_connection_actions,
    scope_fields,
)
from oc8.guardrails.legacy import rules_from_legacy
from oc8.guardrails.model import GuardrailRule, GuardrailSet, RuleScope
from oc8.guardrails.validate import RuleRefused, check_against, parse_for_save

SCOPES = {"read": ["mail_read"], "modify": ["mail_send", "mail_delete"]}
ATTRS = [
    {"key": "recipient_domain", "label": "Empfänger-Domain", "datatype": "string", "tools": []},
    {"key": "priority", "label": "Priorität", "datatype": "enum", "enum_values": ["low", "high"]},
]


@dataclass
class _Listed:
    name: str
    parameters: dict[str, Any]
    annotations: dict[str, Any] | None = None


LISTING = [
    _Listed(
        "mail_send",
        {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "count": {"type": "integer"},
                "attachments": {"type": "array"},
                "urgent": {"type": "boolean"},
                "mode": {"enum": ["a", "b"]},
            },
        },
    ),
    _Listed("mail_delete", {"type": "object", "properties": {}}, {"destructiveHint": True}),
]


def _catalog(listing: Any = LISTING, value_spec: bool = True) -> Any:
    return build_connection_actions(
        "mail",
        label="Mail",
        scopes=SCOPES,
        config={},
        tool_labels={"mail_send": {"verb": "Sent", "object": "a mail"}},
        guardrail_attributes=ATTRS,
        value_spec=value_spec,
        listing=listing,
    )


def test_catalog_lists_capa_fields_first() -> None:
    catalog = _catalog()
    assert catalog.schema_known
    send = next(a for a in catalog.actions if a.tool == "mail_send")
    assert send.label == "Sent a mail"
    assert send.right == "modify"
    refs = [(f.ref.source, f.ref.key or f.ref.path) for f in send.fields]
    assert refs == [
        ("capa", "recipient_domain"),
        ("capa", "priority"),
        ("capa", "value_eur"),
        ("arg", "to"),
        ("arg", "count"),
        ("arg", "urgent"),
        ("arg", "mode"),
    ]
    amount = send.fields[2]
    assert amount.label == VALUE_EUR_LABEL and amount.type == "number"
    assert send.fields[1].enum_values == ("low", "high")
    assert send.fields[6].type == "choice"
    assert [(f.ref.key) for f in catalog.connection_fields] == [
        "recipient_domain",
        "priority",
        "value_eur",
    ]


def test_catalog_without_schema_offers_only_capa_fields() -> None:
    catalog = _catalog(listing=None, value_spec=False)
    assert not catalog.schema_known
    assert {a.tool for a in catalog.actions} == {"mail_read", "mail_send", "mail_delete"}
    for action in catalog.actions:
        assert all(f.ref.source == "capa" for f in action.fields)


def test_catalog_keeps_each_listed_tools_input_schema() -> None:
    by_tool = {a.tool: a for a in _catalog().actions}
    assert by_tool["mail_send"].input_schema == LISTING[0].parameters
    # Offered by the scopes but not listed: no schema.
    assert by_tool["mail_read"].input_schema is None
    assert all(a.input_schema is None for a in _catalog(listing=None).actions)


def test_catalog_tiers_and_kinds() -> None:
    catalog = _catalog()
    by_tool = {a.tool: a for a in catalog.actions}
    assert (by_tool["mail_read"].tier, by_tool["mail_read"].kind) == ("read", "read")
    assert by_tool["mail_send"].kind == "write"
    # The warm listing's annotation raises the tier, as the gate tiers it.
    assert by_tool["mail_delete"].tier == "destructive"
    assert by_tool["mail_delete"].kind == "delete"
    # A label that needs the call's arguments falls back to the name.
    assert by_tool["mail_read"].label == "mail read"


def test_admin_rows_from_closed_frame() -> None:
    frame = {
        "closed": True,
        "tools": {
            "mail": {
                "enabled": True,
                "read": True,
                "modify": False,
                "approval_actions": ["mail_send"],
                "limits": [{"tools": ["mail_send"], "max": 9, "per": "day"}],
            },
            "odoo": {"enabled": False},
            "crm": {"enabled": True, "read": True, "modify": True, "approval_eur": 500},
        },
    }
    assert admin_rows(frame) == [
        AdminRow("crm", None, None, "approval", "approval_from_eur:500"),
        AdminRow("mail", None, "change", "never", "no_change"),
        AdminRow("mail", "mail_send", None, "approval", "approval"),
        AdminRow("mail", "mail_send", None, "never", "limit:9/day"),
        AdminRow("odoo", None, None, "never", "off"),
    ]
    assert admin_rows({"tools": frame["tools"]}) == []
    assert admin_rows(None) == []


def test_migrated_frame_limits_are_the_admins() -> None:
    frame = {
        "closed": True,
        "tools": {
            "mail": {
                "enabled": True,
                "read": True,
                "modify": True,
                "limits": [{"tools": ["mail_send"], "max": 9, "per": "day"}],
            }
        },
    }
    narrowing = {
        "tools": {
            "mail": {
                "enabled": True,
                "read": True,
                "modify": True,
                "limits": [{"tools": ["mail_read"], "max": 3, "per": "hour"}],
            }
        }
    }
    gs = rules_from_legacy(
        frame=frame, narrowing=narrowing, definition={}, agent_threshold_eur=None, admin_frame=True
    )
    limits = {r.limit.tools[0]: r.id for r in gs.rules if r.limit and r.limit.tools}
    assert admin_rule_ids(gs, frame) == {limits["mail_send"]}
    assert admin_rule_ids(gs, {"tools": frame["tools"]}) == frozenset()


# -- save checks -----------------------------------------------------------------


def _rule(rule_id: str, scope: dict[str, Any], state: Any = "approval", **kw: Any) -> GuardrailRule:
    return GuardrailRule(id=rule_id, scope=RuleScope(**scope), state=state, **kw)


def _check(*rules: GuardrailRule, locked: dict[str, str] | None = None) -> None:
    check_against(
        GuardrailSet(rules=list(rules)),
        assigned={"mail"},
        catalog=[_catalog()],
        locked=locked or {},
    )


def test_refuses_unknown_connection_and_tool() -> None:
    with pytest.raises(RuleRefused) as exc:
        _check(_rule("a", {"connection": "mail"}), _rule("b", {"connection": "odoo"}))
    assert (exc.value.code, exc.value.index) == ("unknown_connection", 1)
    with pytest.raises(RuleRefused) as exc:
        _check(_rule("a", {"connection": "mail", "tool": "mail_sned"}))
    assert exc.value.code == "unknown_tool"
    with pytest.raises(RuleRefused) as exc:
        _check(_rule("a", {"connection": "mail", "except_tools": ["nope"]}))
    assert exc.value.code == "unknown_tool"


def test_auto_on_a_destructive_action_needs_the_acknowledged_risk() -> None:
    delete = {"connection": "mail", "tool": "mail_delete"}
    with pytest.raises(RuleRefused) as exc:
        _check(_rule("a", delete, "auto"))
    assert exc.value.code == "risk_not_acknowledged"
    _check(_rule("a", delete, "auto", risk_acknowledged=True))
    _check(_rule("a", {"connection": "mail", "tool": "mail_send"}, "auto"))


def test_admin_rules_stay_as_they_are() -> None:
    from oc8.guardrails.model import RuleLimit, rule_hash

    admin = _rule(
        "m-1", {"connection": "mail"}, None, limit=RuleLimit(max=9, per="day"), origin="migrated"
    )
    _check(admin, locked={"m-1": rule_hash(admin)})
    with pytest.raises(RuleRefused) as exc:
        _check(locked={"m-1": rule_hash(admin)})
    assert exc.value.code == "admin_rule_locked"
    looser = admin.model_copy(update={"limit": RuleLimit(max=99, per="day")})
    with pytest.raises(RuleRefused):
        _check(looser, locked={"m-1": rule_hash(admin)})


def test_an_unchanged_migrated_doubt_condition_does_not_block_a_save() -> None:
    doubt = {
        "id": "m-x",
        "scope": {"connection": "mail"},
        "state": None,
        "conditions": [
            {
                "field": {"source": "capa", "key": "recipients"},
                "type": "number",
                "op": "eq",
                "value": [10],
                "then": "never",
            }
        ],
        "accepted": True,
        "origin": "migrated",
    }
    stored = GuardrailSet(rules=[GuardrailRule.model_validate(doubt)])
    raw = {"schema_version": 1, "basic": "ausgewogen", "rules": [doubt]}
    assert parse_for_save(raw, stored=stored).rules == stored.rules
    with pytest.raises(RuleRefused) as exc:
        parse_for_save(raw, stored=GuardrailSet())
    assert (exc.value.code, exc.value.index) == ("invalid_rule", 0)
    changed = {**doubt, "conditions": [{**doubt["conditions"][0], "value": [11]}]}
    with pytest.raises(RuleRefused):
        parse_for_save({**raw, "rules": [changed]}, stored=stored)


def test_bad_own_action_scopes_and_duplicate_ids_are_refused() -> None:
    own = {"id": "a", "scope": {"own_action": "x"}, "state": "never"}
    with pytest.raises(RuleRefused) as exc:
        parse_for_save({"rules": [own]}, stored=GuardrailSet())
    assert (exc.value.code, exc.value.index) == ("invalid_rule", 0)
    dangling = {"id": "a", "scope": {"connection": "mail", "tool": "t", "own_action": "x"}}
    with pytest.raises(RuleRefused) as exc:
        parse_for_save({"rules": [{**dangling, "state": "never"}]}, stored=GuardrailSet())
    assert (exc.value.code, exc.value.index) == ("unknown_own_action", 0)
    dup = {"id": "a", "scope": {}, "state": "never"}
    with pytest.raises(RuleRefused) as exc:
        parse_for_save({"rules": [dup, dup]}, stored=GuardrailSet())
    assert (exc.value.code, exc.value.index) == ("invalid_rule", 1)


def test_migrated_and_card_origins_only_on_unchanged_rules() -> None:
    """Review M2: `migrated` comes from the migration, `approval_card` from
    the card; a save may keep such a rule but not write a new or changed one."""
    stored_rule = GuardrailRule(
        id="m-1", scope=RuleScope(connection="mail"), state="never", origin="migrated"
    )
    stored = GuardrailSet(rules=[stored_rule])
    kept = stored_rule.model_dump(mode="json")
    assert parse_for_save({"rules": [kept]}, stored=stored).rules == [stored_rule]
    for origin in ("migrated", "approval_card"):
        new = {"id": "n", "scope": {"connection": "mail"}, "state": "never", "origin": origin}
        with pytest.raises(RuleRefused) as exc:
            parse_for_save({"rules": [new]}, stored=stored)
        assert (exc.value.code, exc.value.index) == ("invalid_rule", 0)
    changed = {**kept, "state": "approval"}
    with pytest.raises(RuleRefused):
        parse_for_save({"rules": [changed]}, stored=stored)
    assert parse_for_save({"rules": [{**changed, "origin": "user"}]}, stored=stored).rules


def test_a_misfit_is_exempt_only_under_its_own_id() -> None:
    """Review M4: the same rule content under another id is a new rule."""
    doubt = {
        "id": "m-x",
        "scope": {"connection": "mail"},
        "state": None,
        "conditions": [
            {
                "field": {"source": "capa", "key": "recipients"},
                "type": "number",
                "op": "eq",
                "value": [10],
                "then": "never",
            }
        ],
        "accepted": True,
    }
    stored = GuardrailSet(rules=[GuardrailRule.model_validate(doubt)])
    with pytest.raises(RuleRefused):
        parse_for_save({"rules": [{**doubt, "id": "copy"}]}, stored=stored)


def test_suggestions_keep_only_the_tools_the_connection_lists() -> None:
    suggestion = {
        "key": "quiet",
        "state": "never",
        "tools": ["mail_delete", "not_a_tool"],
        "reason_en": "Why",
        "reason_de": "Warum",
    }
    gone = {**suggestion, "key": "gone", "tools": ["not_a_tool"]}
    catalog = build_connection_actions(
        "mail",
        label="Mail",
        scopes=SCOPES,
        config={},
        tool_labels={},
        guardrail_attributes=[],
        value_spec=False,
        listing=None,
        suggestions=[suggestion, gone],
    )
    [kept] = catalog.suggestions
    assert (kept.key, kept.state, kept.tools) == ("quiet", "never", ("mail_delete",))
    assert (kept.reason_en, kept.reason_de) == ("Why", "Warum")


def test_any_closed_department_frame_is_the_admins() -> None:
    closed = {"tools": {"email": {"enabled": True}}, "closed": True}
    # A standard department's closed frame too, not only a personal one's.
    dept = m.Department(name="Vertrieb", frame=closed)
    assert admin_frame_of(dept) == closed
    assert admin_frame_of(m.Department(name="Offen", frame={})) is None
    assert admin_frame_of(None) is None


# -- every recipient ("Empfänger (alle)") ------------------------------------------

#: A capa's declared recipient paths (`recipients.recipient_fields_spec`).
DECLARED: dict[str, tuple[str, ...]] = {"mail_send": ("to", "cc", "bcc"), "mail_read": ()}


def _declared(
    recipient_fields: Mapping[str, tuple[str, ...]] | None = DECLARED, listing: Any = LISTING
) -> Any:
    return build_connection_actions(
        "mail",
        label="Mail",
        scopes=SCOPES,
        config={},
        tool_labels={},
        guardrail_attributes=[],
        value_spec=False,
        listing=listing,
        capa=recipient_fields is not None,
        recipient_fields=recipient_fields,
    )


def test_the_recipients_field_is_every_recipient_compared_by_domain() -> None:
    assert RECIPIENTS_LABEL == "Empfänger (alle)"
    assert RECIPIENTS_FIELD.ref.source == "recipients"
    assert (RECIPIENTS_FIELD.label, RECIPIENTS_FIELD.type) == ("Empfänger (alle)", "text")
    assert RECIPIENTS_FIELD.ops == ("all_in_domains",)


def test_an_action_with_recipient_arguments_offers_every_recipient() -> None:
    catalog = _declared()
    by_tool = {a.tool: a for a in catalog.actions}
    assert by_tool["mail_send"].fields[-1] == RECIPIENTS_FIELD
    assert RECIPIENTS_FIELD not in catalog.connection_fields
    # Declared to reach nobody, or not declared at all: not offered.
    assert RECIPIENTS_FIELD not in by_tool["mail_read"].fields
    assert RECIPIENTS_FIELD not in by_tool["mail_delete"].fields


def test_an_undeclared_tool_offers_no_recipients_field() -> None:
    """The schema's `to` is only a guess at the recipients: without the
    capa's declaration a domain rule could never loosen there (R1)."""
    undeclared: list[Mapping[str, tuple[str, ...]] | None] = [None, {"mail_read": ()}]
    for declared in undeclared:
        send = next(a for a in _declared(declared).actions if a.tool == "mail_send")
        assert RECIPIENTS_FIELD not in send.fields
        assert ("arg", "to") in [(f.ref.source, f.ref.path) for f in send.fields]


def test_a_declared_tool_offers_every_recipient_without_a_listing() -> None:
    """The declaration is the capa's manifest, not the warm listing, and it
    may name nested paths the schema's top level does not show."""
    declared: dict[str, tuple[str, ...]] = {
        "mail_send": ("message.toRecipients.emailAddress.address",)
    }
    send = next(a for a in _declared(declared, listing=None).actions if a.tool == "mail_send")
    assert send.fields == (RECIPIENTS_FIELD,)


@pytest.mark.parametrize(
    ("scope", "offered"),
    [
        pytest.param({"connection": "mail", "tool": "mail_send"}, True, id="one-tool"),
        pytest.param(
            {"connection": "mail", "tool": "mail_send", "kind": "write"}, True, id="tool-kind"
        ),
        pytest.param({"connection": "mail"}, False, id="connection"),
        pytest.param({"connection": "mail", "kind": "write"}, False, id="kind"),
        pytest.param({}, False, id="everything"),
    ],
)
def test_every_recipient_is_offered_only_on_one_tool(scope: dict[str, Any], offered: bool) -> None:
    fields = scope_fields(RuleScope.model_validate(scope), [_declared()])
    assert (RECIPIENTS_FIELD in fields) is offered
