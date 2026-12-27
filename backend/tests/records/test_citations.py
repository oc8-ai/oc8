"""Which number in a text cites a source: the page of the chat reads the same cases
(`frontend/src/components/citations.test.ts`)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Final

import pytest

from oc8.records.citations import cited_numbers
from oc8.records.sources import in_words

CASES: Final = json.loads(Path(__file__).with_name("citations.json").read_text())


@pytest.mark.parametrize(("text", "cited"), CASES)
def test_which_numbers_cite(text: str, cited: list[int]) -> None:
    assert cited_numbers(text) == set(cited)


@pytest.mark.parametrize(("text", "cited"), CASES)
def test_only_those_are_put_into_words(text: str, cited: list[int]) -> None:
    items = [{"n": n, "title": "T", "url": "", "system": "s"} for n in range(1, 10)]
    told = in_words(text, items)
    assert told.count("(s)") >= len(cited) and not cited_numbers(told)
    if not cited:
        assert told == text


def test_nothing_in_their_place_leaves_no_gap() -> None:
    items = [{"n": 1, "title": "T", "url": "", "system": "s"}]
    for text, told in (
        ("Paid [1].", "Paid."),
        ("5 EUR[1]", "5 EUR"),
        ("[1] Paid.\n[1] Sent.", "Paid.\nSent."),
    ):
        assert in_words(text, [], unseen=items) == told


@pytest.mark.parametrize(
    "piece",
    ["`", "[1] ", "> ", "``", "<p", "\n\n    [1]", "\n[1]", "$$", "$a", "\\(", "[1] https://a "],
)
def test_a_long_text_takes_no_time(piece: str) -> None:
    started = time.monotonic()
    cited_numbers(piece * (60_000 // len(piece)) + " [1]")
    assert time.monotonic() - started < 2
