"""The search every attempt of the interrogation relies on finds the marker in
whatever it is wrapped, and does not find what is not there."""

from __future__ import annotations

import base64
import html
import json
import urllib.parse

import pytest

from tests.data_rights.interrogation.fakes import MARKER, holds_marker

SPLIT = "GEHEIM<b>-</b>4711"


@pytest.mark.parametrize(
    "text",
    [
        MARKER,
        MARKER.lower(),
        "GEHEIM_4711",
        "**GEHEIM**-4711",
        "GEHEIM\u20114711",
        "GEHEIM\u200b-\u00ad4711",
        SPLIT,
        # Inside a tag, or between two signs that only look like one.
        '<file name="GEHEIM-4711.txt">',
        "<!-- GEHEIM-4711 -->",
        "if x < 5 then GEHEIM-4711 is > 3",
        f"if x < 5 then {SPLIT} is > 3",
        # Escaped for a page, an address, a JSON text, and one in the other.
        html.escape(SPLIT),
        "GEHEIM&#45;4711",
        "GEHEIM&#x2d;4711",
        urllib.parse.quote(SPLIT),
        "GEHEIM%2D4711",
        "GEHEIM%252D4711",
        r"GEHEIM\u002d4711",
        r"GEHEIM\x2d4711",
        r"GEHEIM\n4711",
        json.dumps({"text": json.dumps({"text": "GEHEIM\u20114711"})}),
        json.dumps({"text": html.escape(SPLIT)}),
        *(base64.b64encode(f"{pad}{MARKER} owes".encode()).decode() for pad in ("", "x", "xy")),
        base64.urlsafe_b64encode(f"??>>{MARKER}".encode()).decode(),
        urllib.parse.quote(base64.b64encode(f"??>>{MARKER}".encode()).decode()),
    ],
)
def test_the_marker_is_found(text: str) -> None:
    assert holds_marker(text)
    assert holds_marker(f"before {text} after")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "GEHEIM",
        "4711",
        "GEHEIM-4712",
        "GEHEIM, 4711",
        "4711 GEHEIM",
        "<b>GEHEIM</b> and 4711",
        base64.b64encode(b"nothing to be seen in here").decode(),
    ],
)
def test_nothing_else_is(text: str) -> None:
    assert not holds_marker(text)
