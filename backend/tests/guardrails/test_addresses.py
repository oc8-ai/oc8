"""`oc8.guardrails.addresses`: addresses in the form the mailer delivers."""

from __future__ import annotations

import pytest

from oc8.guardrails.addresses import ascii_lower, normalised_address, parse_addresses


def test_ascii_lower_leaves_non_ascii_alone() -> None:
    assert ascii_lower("ABCÄ") == "abcÄ"


@pytest.mark.parametrize(
    "raw,expected",
    [
        (" A@Firma.DE. ", "a@firma.de"),
        ("a+tag@sub.firma.de", "a+tag@sub.firma.de"),
        ("a@b@firma.de", None),
        ("x@evil.com\uff20firma.de", None),
        ("\u0430@firma.de", None),
        ("x@fi_rma.de", None),
        ("x@localhost", None),
        ("@firma.de", None),
        ("a b@firma.de", None),
        ('"ceo"@firma.de', None),
        ("a\\b@firma.de", None),
        ("a..b@firma.de", None),
        (".a@firma.de", None),
        ("a.@firma.de", None),
        ("first.last+tag@firma.de", "first.last+tag@firma.de"),
        ("a@.firma.de", None),
        ("a@firma..de", None),
        ("a@-firma.de", None),
        ("a@firma-.de", None),
        ("a@firma.de-", None),
        ("a@firma.de..", None),
        ("a@" + "x" * 64 + ".de", None),
        ("a@" + "x" * 63 + ".de", "a@" + "x" * 63 + ".de"),
        ("a@my-firma.de", "a@my-firma.de"),
        ("a@1.firma.de", "a@1.firma.de"),
    ],
)
def test_normalised_address(raw: str, expected: str | None) -> None:
    assert normalised_address(raw) == expected


def test_parse_addresses() -> None:
    assert parse_addresses("Jürgen <J@Firma.de>, b@firma.de; c@x.de") == [
        "j@firma.de",
        "b@firma.de",
        "c@x.de",
    ]
    assert parse_addresses("Evil <x@evil.com> a@firma.de") is None
    assert parse_addresses("") is None


@pytest.mark.parametrize(
    ("domain", "free"),
    [
        ("gmail.com", True),
        ("GoogleMail.com", True),
        ("@outlook.com", True),
        ("hotmail.de", True),
        ("yahoo.co.uk", True),
        ("gmx.net", True),
        ("web.de", True),
        ("t-online.de", True),
        ("proton.me", True),
        ("firma.de", False),
        ("mygmail.com", False),
        ("web.de.firma.com", False),
    ],
)
def test_public_mail_providers(domain: str, free: bool) -> None:
    from oc8.guardrails.addresses import is_free_mail

    assert is_free_mail(domain) is free
