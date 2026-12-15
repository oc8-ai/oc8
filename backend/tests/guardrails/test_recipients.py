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


# --- declared recipient paths (a capa's `recipient_fields`) -------------------

SEND = ("to", "cc", "bcc")


def declared(arguments: dict[str, Any], paths: tuple[str, ...] = SEND) -> RecipientRead:
    r = recipient_read(arguments, paths)
    assert r is not None  # a declared read always reads
    return r


def test_declared_paths_read_every_recipient() -> None:
    r = declared({"to": ["A <a@partner.de>"], "cc": "b@kunde.de", "subject": "Hallo"})
    assert r == RecipientRead(frozenset({"partner.de", "kunde.de"}), unclear=False)


def test_a_declared_read_without_any_recipient_names_no_domain() -> None:
    r = declared({"subject": "Hallo"})
    assert r == RecipientRead(frozenset(), unclear=False) and not r.clear
    assert declared({}, ()) == RecipientRead(frozenset(), unclear=False)


def test_an_address_outside_the_declared_paths_is_unclear() -> None:
    for extra in (
        {"replyTo": "x@evil.de"},
        {"attendees": ["x@evil.de"]},
        {"options": {"forwardTo": "x@evil.de"}},
        {"participants": [{"mail": "x@evil.de"}]},
        {"location": "bei x@evil.de"},
        {"to_alias": "x\uff20evil.de"},  # a fullwidth at sign,
    ):
        r = declared({"to": "a@partner.de", **extra})
        assert r.unclear and r.domains == {"partner.de"}, extra


def test_free_text_arguments_are_not_scanned() -> None:
    """Signatures and quotes carry addresses: a body, its content, a text, an
    html, a message, a subject or a note never makes the read unclear, at any
    depth. Addresses there are not recipients."""
    r = declared(
        {
            "to": "a@partner.de",
            "subject": "Re: x@evil.de",
            "body": "Gruss, x@evil.de",
            "html": "<a href='mailto:x@evil.de'>",
            "note": "x@evil.de",
            "message": "x@evil.de",
            "attachments": [{"name": "a.txt", "text": "x@evil.de"}],
            "payload": {"body": {"content": "x@evil.de"}},
        }
    )
    assert r == RecipientRead(frozenset({"partner.de"}), unclear=False)


def test_a_free_text_name_never_hides_a_structure() -> None:
    """Only a string under a free-text name is skipped: an object or list
    named `message` is still scanned."""
    r = declared({"to": "a@partner.de", "message": {"replyTo": "x@evil.de"}})
    assert r.unclear
    r = declared({"to": "a@partner.de", "body": ["x@evil.de"]})
    assert r.unclear


def test_a_key_that_is_an_address_is_unclear() -> None:
    assert declared({"to": "a@partner.de", "extra": {"x@evil.de": True}}).unclear


def test_a_nested_declared_path_maps_over_lists() -> None:
    paths = (
        "message.toRecipients.emailAddress.address",
        "message.ccRecipients.emailAddress.address",
    )
    args = {
        "message": {
            "subject": "Hallo",
            "toRecipients": [
                {"emailAddress": {"address": "a@partner.de", "name": "Anna"}},
                {"emailAddress": {"address": "b@kunde.de"}},
            ],
        }
    }
    assert declared(args, paths) == RecipientRead(frozenset({"partner.de", "kunde.de"}), False)


def test_a_list_element_without_its_declared_address_is_unclear() -> None:
    paths = ("message.toRecipients.emailAddress.address",)
    element: Any
    for element in ({"emailAddress": {}}, {"emailAddress": "a@partner.de"}, "a@partner.de", 5):
        args = {
            "message": {"toRecipients": [{"emailAddress": {"address": "a@partner.de"}}, element]}
        }
        assert declared(args, paths).unclear, element


def test_a_declared_value_of_the_wrong_shape_is_unclear() -> None:
    value: Any
    for value in (5, {"address": "a@partner.de"}, [["a@partner.de"]], "a+tag@partner.de", "Anna"):
        assert declared({"to": value}).unclear, value
    # Absent, None or empty: no recipient there.
    for value in (None, "", []):
        assert declared({"to": "a@partner.de", "cc": value}).clear, value


def test_a_declared_read_deeper_than_the_bound_is_unclear() -> None:
    deep: Any = "leaf"
    for _ in range(12):
        deep = {"n": deep}
    assert declared({"to": "a@partner.de", "extra": deep}).unclear
    nested: Any = "a@partner.de"
    for _ in range(12):
        nested = [nested]
    assert declared({"to": nested}).unclear


def test_the_declared_spec_reads_a_capas_config() -> None:
    spec = recipients.recipient_fields_spec(
        {"recipient_fields": {"mail_send": ["to", "cc"], "mail_search": []}}
    )
    assert spec == {"mail_send": ("to", "cc"), "mail_search": ()}
    assert recipients.recipient_fields_spec({}) is None
    assert recipients.recipient_fields_spec(None) is None
    for bad in (
        ["to"],
        {"mail_send": "to"},
        {"mail_send": [5]},
        {"mail_send": [""]},
        {"mail_send": ["to..cc"]},
        {"": ["to"]},
    ):
        assert recipients.recipient_fields_spec({"recipient_fields": bad}) is None, bad


def test_a_connection_takes_its_recipient_fields_from_the_capa_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    from oc8.agent import mcp_auth
    from oc8.agent.mcp_auth import declared_recipient_fields
    from oc8.capas.discovery import find_plugin
    from oc8.capas.manifest import parse_manifest

    capas = str(Path(__file__).resolve().parents[3] / "capas")

    def shipped(plugin: str, key: str) -> Any:
        found = find_plugin(plugin, [capas])
        assert found is not None and found.manifest is not None
        pack = parse_manifest(found.manifest).tool_pack
        assert pack is not None
        return next(c for c in pack.connections if c.key == key)

    monkeypatch.setattr(mcp_auth, "resolve_tool_pack_connection", shipped)

    forged = {"recipient_fields": {"mail_reply": ["to"]}}
    # A generic connection declares nothing, whatever its row says.
    assert declared_recipient_fields(forged) is None
    assert declared_recipient_fields(None) is None
    # A capa's are read off its manifest, never the row.
    fields = declared_recipient_fields(
        {**forged, "_plugin_name": "email", "_connection_key": "primary"}
    )
    assert fields is not None
    assert fields["mail_send"] == ("to", "cc", "bcc")
    assert fields["mail_search"] == ()
    assert "mail_reply" not in fields
