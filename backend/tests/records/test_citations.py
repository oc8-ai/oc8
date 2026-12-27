"""Which number in a text is a citation: the page of the chat reads the same cases
(`frontend/src/components/citations.test.ts`)."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Final

import pytest

from oc8.records.citations import cited_numbers
from oc8.records.sources import in_words

CASES: Final = json.loads(Path(__file__).with_name("citations.json").read_text())


@pytest.mark.parametrize(("text", "cited"), CASES)
def test_only_a_mark_behind_a_statement_is_a_citation(text: str, cited: list[int]) -> None:
    assert cited_numbers(text) == set(cited)


@pytest.mark.parametrize(("text", "cited"), CASES)
def test_all_else_stays_as_it_was_written(text: str, cited: list[int]) -> None:
    items = [{"n": n, "title": "T", "url": "", "system": "s"} for n in range(1, 10)]
    told = in_words(text, [], unseen=items)
    if not cited:
        assert told == text
    assert not cited_numbers(told)


def test_a_text_that_was_cleaned_stays_as_it_is() -> None:
    """A held call is cleaned once more when it is sent, and has to be the approved one."""
    dice = random.Random(7)
    some = ["[1]", "[2]", " ", " ", "\n", "a", "ids", ":", "=", ",", "(", ")", "`", "- ", "    "]
    some += ["https://a.test", "x_y in ", ".", '"', ">", "```", "[", "]"]
    items = [{"n": n, "title": "T", "url": "", "system": "s"} for n in (1, 2)]
    for _ in range(20_000):
        text = "".join(dice.choices(some, k=dice.randint(1, 12)))
        for told, unseen in (([], items), (items, [])):
            once = in_words(text, told, "name", unseen=unseen)
            assert in_words(once, told, "name", unseen=unseen) == once, repr(text)


@pytest.mark.parametrize("piece", ["`", "[1] ", "> ", "``", "<p", "    [1]", "- ", "\n[1]", "$$"])
def test_a_long_text_takes_no_time(piece: str) -> None:
    started = time.monotonic()
    cited_numbers(piece * (60_000 // len(piece)) + " [1]")
    assert time.monotonic() - started < 2
