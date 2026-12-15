"""The instant parser (`oc8.guardrails.instant.parse_instant`) against the
test vectors it shares with the browser (`fixtures/instant_parse_cases.json`),
plus what the vectors cannot say: drafts are never accepted, address rules
use only the forms the evaluator reads safely, and every draft is checkable."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from oc8.guardrails.catalog import ActionEntry, ConnectionActions, FieldOption
from oc8.guardrails.instant import RuleDraft, parse_instant
from oc8.guardrails.model import FieldRef, RuleScope
from oc8.guardrails.status import check_rule

_FIXTURE = Path(__file__).parent / "fixtures" / "instant_parse_cases.json"


def _load() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    return data


def _field(raw: dict[str, Any]) -> FieldOption:
    return FieldOption(
        ref=FieldRef.model_validate(raw["ref"]),
        label=raw["label"],
        type=raw["type"],
        ops=tuple(raw["ops"]),
        enum_values=tuple(raw.get("enum_values", [])),
    )


def catalog_from_json(raw: list[dict[str, Any]]) -> list[ConnectionActions]:
    """ConnectionActions from their JSON form (the fixture's `catalogs`)."""
    return [
        ConnectionActions(
            connection=c["connection"],
            label=c["label"],
            actions=tuple(
                ActionEntry(
                    tool=a["tool"],
                    label=a["label"],
                    kind=a["kind"],
                    tier=a["tier"],
                    right=a["right"],
                    fields=tuple(_field(f) for f in a["fields"]),
                )
                for a in c["actions"]
            ),
            connection_fields=tuple(_field(f) for f in c["connection_fields"]),
            schema_known=c["schema_known"],
        )
        for c in raw
    ]


def load_cases() -> list[Any]:
    data = _load()
    return [
        pytest.param(case, id=f"{i:02d}-{case['text'].strip()[:40]}")
        for i, case in enumerate(data["cases"])
    ]


def _catalog(name: str) -> list[ConnectionActions]:
    return catalog_from_json(_load()["catalogs"][name])


def dump(draft: RuleDraft | None) -> dict[str, Any] | None:
    """The fixture's `expected` form of a draft."""
    if draft is None:
        return None
    raw = draft.rule.model_dump(mode="json", exclude_none=True)
    scope = {k: v for k, v in raw["scope"].items() if v != []}
    limit = raw.get("limit")
    return {
        "scope": scope,
        "state": draft.rule.state,
        "conditions": raw["conditions"],
        "limit": limit,
    }


def _parse(case: dict[str, Any]) -> RuleDraft | None:
    hint = case["scope_hint"]
    return parse_instant(
        case["text"],
        catalog=_catalog(case["catalog_ref"]),
        scope_hint=RuleScope.model_validate(hint) if hint is not None else None,
        internal_domains=case["internal_domains"],
    )


def test_fixture_has_about_thirty_cases() -> None:
    assert len(_load()["cases"]) >= 30


@pytest.mark.parametrize("case", load_cases())
def test_instant_parse_fixture(case: dict[str, Any]) -> None:
    draft = _parse(case)
    assert dump(draft) == case["expected"]
    if draft is not None:
        assert list(draft.hints) == case.get("hints", [])


@pytest.mark.parametrize("case", load_cases())
def test_every_draft_is_unaccepted_checkable_and_says_what_it_does(case: dict[str, Any]) -> None:
    draft = _parse(case)
    if draft is None:
        return
    assert draft.via == "instant"
    assert draft.rule.accepted is False
    assert draft.rule.origin == "user"
    assert draft.rule.text == case["text"]
    assert draft.understood_as_de and draft.understood_as_en
    assert draft.rule.understood_as == draft.understood_as_de
    assert check_rule(draft.rule, _catalog(case["catalog_ref"])).check == "checkable"


@pytest.mark.parametrize("case", load_cases())
def test_address_rules_use_only_the_safe_forms(case: dict[str, Any]) -> None:
    draft = _parse(case)
    if draft is None:
        return
    for cond in draft.rule.conditions:
        if cond.type != "text":
            continue
        assert cond.op in ("ends_with", "eq")
        assert isinstance(cond.value, str) and "@" in cond.value
        if cond.op == "ends_with":
            assert cond.value.startswith("@")
        assert cond.value == cond.value.lower()


def test_ambiguous_amount_field_goes_to_interpreter() -> None:
    two_number_fields = _catalog("odoo_two_numbers")
    assert (
        parse_instant(
            "bis 5000 €",
            catalog=two_number_fields,
            scope_hint=RuleScope(connection="odoo"),
            internal_domains=[],
        )
        is None
    )


def test_internal_recipients_without_domain_is_none() -> None:
    assert (
        parse_instant(
            "nur interne Empfänger",
            catalog=_catalog("mail"),
            scope_hint=RuleScope(connection="email", tool="mail_send"),
            internal_domains=[],
        )
        is None
    )


def test_headline_example_reads_back_in_both_languages() -> None:
    draft = parse_instant(
        "Rechnungen bis 5000 € darf er selbst senden, darüber fragen",
        catalog=_catalog("odoo_actions"),
        scope_hint=RuleScope(connection="odoo", tool="invoice_send"),
        internal_domains=[],
    )
    assert draft is not None
    assert draft.understood_as_de == (
        "Rechnung senden (Odoo): wenn Betrag (€) bis 5.000 €: selbstständig; sonst mit Freigabe"
    )
    assert draft.understood_as_en == (
        "Rechnung senden (Odoo): if Betrag (€) up to €5,000: on its own; otherwise with approval"
    )


def test_exact_address_deny_carries_the_hint() -> None:
    draft = parse_instant(
        "nie an chef@konkurrenz.de",
        catalog=_catalog("mail"),
        scope_hint=RuleScope(connection="email", tool="mail_send"),
        internal_domains=[],
    )
    assert draft is not None
    assert draft.hints == ("exact_address_deny",)
    domain = parse_instant(
        "nie an @konkurrenz.de",
        catalog=_catalog("mail"),
        scope_hint=RuleScope(connection="email", tool="mail_send"),
        internal_domains=[],
    )
    assert domain is not None and domain.hints == ()


@pytest.mark.parametrize(
    "text",
    [
        "nur an @fïrma.de",
        "nur an @firma",
        'nur an "bob"@firma.de',
        "nur an bob\uff20firma.de",  # a fullwidth at sign
    ],
)
def test_odd_addresses_go_to_the_interpreter(text: str) -> None:
    assert (
        parse_instant(
            text,
            catalog=_catalog("mail"),
            scope_hint=RuleScope(connection="email", tool="mail_send"),
            internal_domains=[],
        )
        is None
    )


def test_two_named_connections_go_to_the_interpreter() -> None:
    assert (
        parse_instant(
            "E-Mail und Odoo: nur mit Freigabe",
            catalog=_catalog("mail_odoo"),
            scope_hint=None,
            internal_domains=[],
        )
        is None
    )


def test_conflicting_states_go_to_the_interpreter() -> None:
    assert (
        parse_instant(
            "selbstständig, aber nie",
            catalog=_catalog("mail"),
            scope_hint=RuleScope(connection="email"),
            internal_domains=[],
        )
        is None
    )


def test_not_without_approval_is_approval() -> None:
    draft = parse_instant(
        "nicht ohne Freigabe",
        catalog=_catalog("mail"),
        scope_hint=RuleScope(connection="email"),
        internal_domains=[],
    )
    assert draft is not None and draft.rule.state == "approval"


# -- every recipient ("Empfänger (alle)") ------------------------------------------


def _domains_rule(domains: list[str], then: str = "auto", state: Any = None) -> Any:
    from oc8.guardrails.model import GuardrailRule

    return GuardrailRule.model_validate(
        {
            "id": "learned",
            "scope": {"connection": "mail", "tool": "mail_send", "kind": "outward"},
            "state": state,
            "accepted": True,
            "origin": "learned",
            "yields_to_conditions": True,
            "conditions": [
                {
                    "field": {"source": "recipients"},
                    "type": "text",
                    "op": "all_in_domains",
                    "value": domains,
                    "then": then,
                }
            ],
        }
    )


LEARNED_DOMAINS_2 = _domains_rule(["kunde.de", "partner.de"])


def _mail_catalog() -> list[ConnectionActions]:
    from oc8.guardrails.catalog import RECIPIENTS_FIELD

    send = ActionEntry(
        tool="mail_send",
        label="E-Mail senden",
        kind="outward",
        tier="outward",
        right="modify",
        fields=(RECIPIENTS_FIELD,),
    )
    return [
        ConnectionActions(
            connection="mail",
            label="Mail",
            actions=(send,),
            connection_fields=(),
            schema_known=False,
            recipient_fields={"mail_send": ("to", "cc", "bcc")},
        )
    ]


def test_understood_as_words_a_domain_rule() -> None:
    from oc8.guardrails.instant import understood_as

    assert understood_as(LEARNED_DOMAINS_2, _mail_catalog()) == (
        "E-Mail senden (Mail): wenn jeder Empfänger bei @kunde.de oder @partner.de ist: "
        "selbstständig",
        "E-Mail senden (Mail): if every recipient is at @kunde.de or @partner.de: on its own",
    )


@pytest.mark.parametrize(
    ("domains", "de", "en"),
    [
        pytest.param(["partner.de"], "@partner.de", "@partner.de", id="one"),
        pytest.param(
            ["partner.de", "kunde.de", "b.de"],
            "@partner.de, @kunde.de oder @b.de",
            "@partner.de, @kunde.de or @b.de",
            id="three-in-rule-order",
        ),
    ],
)
def test_understood_as_lists_the_domains_in_rule_order(
    domains: list[str], de: str, en: str
) -> None:
    from oc8.guardrails.instant import understood_as

    said_de, said_en = understood_as(_domains_rule(domains), _mail_catalog())
    assert said_de == f"E-Mail senden (Mail): wenn jeder Empfänger bei {de} ist: selbstständig"
    assert said_en == f"E-Mail senden (Mail): if every recipient is at {en}: on its own"


def test_understood_as_words_a_tightening_domain_rule_as_any_recipient() -> None:
    """A tightening condition holds when any one recipient is in the set or
    a subdomain of it (`compare`), so it says so, not "every"."""
    from oc8.guardrails.instant import understood_as

    rule = _domains_rule(["konkurrenz.de", "b.de"], "never", "auto")
    assert understood_as(rule, _mail_catalog()) == (
        "E-Mail senden (Mail): wenn ein Empfänger bei @konkurrenz.de oder @b.de ist "
        "(auch Subdomains): nie; sonst selbstständig",
        "E-Mail senden (Mail): if any recipient is at @konkurrenz.de or @b.de "
        "(subdomains too): never; otherwise on its own",
    )


def test_the_parser_never_writes_a_domain_rule() -> None:
    """The instant parser reads address rules onto argument fields only; a
    scope offering every recipient gives it no address field to use."""
    draft = parse_instant(
        "E-Mails an @partner.de selbstständig senden",
        catalog=_mail_catalog(),
        scope_hint=RuleScope(connection="mail", tool="mail_send"),
        internal_domains=[],
    )
    assert draft is None or all(c.field.source != "recipients" for c in draft.rule.conditions)
