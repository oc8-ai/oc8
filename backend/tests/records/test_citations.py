"""Which number in a text cites a source: the page of the chat reads the same cases
(`frontend/src/components/citations.test.ts`)."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Final

import pytest

from oc8.records.citations import cited_numbers, listed_marks, replaceable_marks
from oc8.records.sources import in_words

CASES: Final = json.loads(Path(__file__).with_name("citations.json").read_text())


@pytest.mark.parametrize(("text", "cited"), CASES)
def test_which_numbers_cite(text: str, cited: list[int]) -> None:
    assert cited_numbers(text) == set(cited)


#: Outside the chat a number is replaced, and each of these could be something else.
REPLACED: Final[list[tuple[str, list[int]]]] = [
    ("A customer [1].", [1]),
    ("Paid [1][2], [3],[4] and ([5]).", [1, 2, 3, 4, 5]),
    ("**Solar21** owes 5 EUR.[1]", [1]),
    ("Source: [1]", [1]),
    ("- Solar21 is a customer [1]\n    - with an invoice [2]", [1, 2]),
    ("1. Solar21 [1]\n\n    It pays late [2].", [1, 2]),
    ("| Name | Owes |\n| --- | --- |\n| Solar21 | 5 EUR [1] |", [1]),
    ("> They pay late [1].", [1]),
    ("[1] [2]", [1, 2]),
    ("Not a mark: [x] [100] []", []),
    ("As your lawyer wrote in [1]:\n[1] https://law.test/ruling", []),
    ("The law [1] says so, and we do [2].\n\n[1]: https://law.test/ruling", [2]),
    ("See [1].\n\n**[1]** The ruling", []),
    ("See [1].\n- [1] The ruling", []),
    ("See [1].\n> [1] The ruling", []),
    ("See [1].\n[1]\nhttps://law.test/ruling", []),
    ("<p>See [1].</p><p>[1] The ruling</p>", []),
    ("x = rows[1]", []),
    ("f(x)[1] and rows[0][1]", []),
    ("a customer[1]", []),
    ("[the ruling][1]", []),
    ("[1](https://law.test) and [[1]]", []),
    ('ids = [1] and {"ids": [1]} and x=[1]', []),
    ("ids: [1]", []),
    ("[('id', 'in', [1])] and partner_id in [1]", []),
    ("scan [1].pdf", []),
    ("`a [1]` and ``b ` [1]``", []),
    ("```\na [1]\n```\nb [2]", [2]),
    ("~~~\na [1]\n~~~\nb [2]", [2]),
    ("```\na [1]", []),
    ("$$a [1]$$", []),
    ("<pre>a [1]</pre> b [2]", []),
    ("So:\n\n    print [1]\n\nand [2]", [2]),
    ("So:\n\tprint [1]", []),
    ('{"ids": [1], "note": "Paid [1]."}', []),
    ('[{"note": "Paid [1]."}]', []),
]


@pytest.mark.parametrize(("text", "replaced"), REPLACED)
def test_only_what_surely_cites_is_replaced(text: str, replaced: list[int]) -> None:
    items = [{"n": n, "title": "T", "url": "", "system": "s"} for n in range(1, 10)]
    assert {int(match[1]) for match in replaceable_marks(text)} == set(replaced)
    assert (in_words(text, items) == text) is (not replaced)


def test_and_nothing_the_chat_does_not_list() -> None:
    dice = random.Random(7)
    some = ["[1]", "[2]", " ", " ", "\n", "\n\n", "a", "ids", ":", "=", ",", "(", ")", "`", "- "]
    some += ["    ", "https://a.test", "$", '"', ">", "```", "[", "]", "{", "}"]
    for _ in range(20_000):
        text = "".join(dice.choices(some, k=dice.randint(1, 12)))
        replaced = {match.start() for match in replaceable_marks(text)}
        assert replaced <= {match.start() for match in listed_marks(text)}, repr(text)


@pytest.mark.parametrize(
    "piece",
    ["`", "[1] ", "> ", "``", "<p", "\n\n    [1]", "\n[1]", "$$", "$a", "\\(", "[1] https://a "],
)
def test_a_long_text_takes_no_time(piece: str) -> None:
    started = time.monotonic()
    text = piece * (60_000 // len(piece)) + " [1]"
    cited_numbers(text)
    replaceable_marks(text)
    assert time.monotonic() - started < 2
