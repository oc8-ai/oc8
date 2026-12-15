"""The recipient reader (`oc8.guardrails.recipients`): one definition of a
call's recipient domains for the domain condition and the learning signal."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.guardrails import instant, recipients
from oc8.guardrails.recipients import (
    RecipientRead,
    canonical_domain,
    is_recipient_name,
    recipient_read,
)


def test_to_cc_and_bcc_are_read_together() -> None:
    r = recipient_read(
        {"to": "A <a@Partner.de>", "cc": ["b@kunde.de"], "bcc": "c@partner.de; d@kunde.de"}
    )
    assert r == RecipientRead(frozenset({"partner.de", "kunde.de"}), unclear=False)
    assert r.clear


def test_a_recipient_named_key_counts_whatever_its_case() -> None:
    r = recipient_read({"To": "a@x.de", "ccRecipients": "b@y.de"})
    assert r == RecipientRead(frozenset({"x.de", "y.de"}), unclear=False)
    assert is_recipient_name("TORECIPIENTS") and is_recipient_name("Bcc")
    assert not is_recipient_name("subject")


def test_a_nested_recipient_name_makes_the_call_unclear() -> None:
    r = recipient_read(
        {"to": "a@x.de", "message": {"toRecipients": [{"emailAddress": {"address": "b@y.de"}}]}}
    )
    assert r is not None and r.unclear and not r.clear
    assert "x.de" in r.domains


def test_a_nested_recipient_name_alone_is_unclear_not_none() -> None:
    r = recipient_read({"message": {"items": [{"ccRecipients": []}]}})
    assert r is not None and r.unclear


def test_a_structure_deeper_than_the_bound_is_unclear() -> None:
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(12):
        deep = {"n": deep}
    r = recipient_read({"to": "a@x.de", "body": deep})
    assert r is not None and r.unclear


def test_a_subaddress_is_unclear() -> None:
    r = recipient_read({"to": "ceo+x@partner.de"})
    assert r is not None and r.unclear and not r.clear


@pytest.mark.parametrize("raw", ["ceo%evil.de@partner.de", "evil.de!ceo@partner.de"])
def test_a_routing_local_part_is_unclear(raw: str) -> None:
    # percent-hack and bang paths can route mail beyond the domain, like +tag
    r = recipient_read({"to": raw})
    assert r is not None and r.unclear and not r.clear


def test_an_uppercase_domain_with_a_trailing_dot_reads_canonically() -> None:
    assert recipient_read({"to": "a@X.DE."}) == RecipientRead(frozenset({"x.de"}), False)


def test_a_subdomain_stays_distinct_from_its_parent() -> None:
    r = recipient_read({"to": "a@mail.x.de, b@x.de"})
    assert r == RecipientRead(frozenset({"mail.x.de", "x.de"}), False)


def test_a_nested_list_is_unclear() -> None:
    r = recipient_read({"to": [["a@x.de"]]})
    assert r is not None and r.unclear


def test_a_bare_idn_address_is_unclear() -> None:
    r = recipient_read({"to": "a@bücher.de"})
    assert r is not None and r.unclear


@pytest.mark.parametrize(
    "raw", ['"q"@x.de', "a@\uff58.de", "a\uff20x.de", "a@x", 7, {"address": "a@x.de"}]
)
def test_anything_but_plain_addresses_is_unclear(raw: Any) -> None:
    r = recipient_read({"to": raw})
    assert r is not None and r.unclear


def test_a_non_string_inside_a_list_is_unclear() -> None:
    r = recipient_read({"to": ["a@x.de", None]})
    assert r is not None and r.unclear


def test_no_recipient_field_is_none() -> None:
    assert recipient_read({"subject": "x"}) is None
    assert recipient_read({"message": {"subject": "x", "lines": [{"a": 1}]}}) is None


def test_empty_recipients_read_as_none_clear() -> None:
    r = recipient_read({"to": "", "cc": []})
    assert r == RecipientRead(frozenset(), False)
    assert not r.clear


@pytest.mark.parametrize(
    "raw, out",
    [
        ("@Partner.DE.", "partner.de"),
        ("partner.de", "partner.de"),
        ("a@b.de", None),
        ("localhost", None),
        ("xn--bcher-kva.de", "xn--bcher-kva.de"),
        ("bücher.de", None),
        ("", None),
        ("partner.de..", None),
    ],
)
def test_canonical_domain(raw: str, out: str | None) -> None:
    assert canonical_domain(raw) == out


def test_the_instant_parser_uses_the_same_recipient_paths() -> None:
    assert vars(instant)["RECIPIENT_PATHS"] is recipients.RECIPIENT_PATHS
    assert recipients.MAX_DOMAINS == 50


def test_the_depth_bound_is_the_facts_bound() -> None:
    from oc8.guardrails import facts

    assert recipients._MAX_DEPTH == facts._MAX_DEPTH
