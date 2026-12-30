"""Whether a wording stood in what the person was shown, as a piece of its own."""

from __future__ import annotations

import signal
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from oc8.copilot.wording import is_among, pieces_of, says_something

ANNA = "Send invoices to Anna"


def stands_in(wording: str, message: str) -> bool:
    return is_among(wording, pieces_of(message))


@pytest.mark.parametrize(
    "message",
    [
        f'I would write "{ANNA}". Is that right?',
        f"Ich schreibe dann „{ANNA}“, ja?",
        f"I would write “{ANNA}”?",
        f"J'écris « {ANNA} » ?",
        f"Ich schreibe »{ANNA}«.",
        f'New: "{ANNA}."',
        f'I would write "**{ANNA}**".',
        f'- **New:** "{ANNA}"',
        f'| "Send none" | "{ANNA}" |',
        f"The change:\n- Send none\n- {ANNA}\n",
        f"The change:\n1. {ANNA}\n2. Send none",
        f"The change:\n* **{ANNA}**",
        f"New:\n> {ANNA}\n\nRight?",
        f"New:\n> **{ANNA}**",
        f"New:\n```\n{ANNA}\n```",
        f"New:\n\n{ANNA.upper()}\n\nRight?",
        f"### {ANNA}\nRight?",
        "New:\n\nSend invoices\nto Anna\n\nRight?",
    ],
)
def test_a_whole_block_or_quotation_counts(message: str) -> None:
    assert stands_in(ANNA, message)


@pytest.mark.parametrize(
    "message",
    [
        f"Never {ANNA.lower()}",
        f'"Never {ANNA.lower()}"',
        f"> Never {ANNA.lower()}",
        f"- Never {ANNA.lower()}",
        f"I note: never **{ANNA.lower()}**",
        f'"Never **{ANNA.lower()}**"',
        f"„Never “{ANNA}” again“",
        f'"Never "{ANNA}""',
        "„Send invoices to „Anna“ never“",
        'Not "Send invoices to "Anna" and Bert"',
        f'"never" {ANNA.lower()} "please"',
        f"{ANNA} and Bert",
        f"**{ANNA}** and Bert",
        f'"{ANNA}…"',
        f"{ANNA}...",
        f"New: {ANNA}",
        f"New: **{ANNA}**",
        "Shall I change it?",
        "",
    ],
)
def test_a_part_of_a_longer_one_does_not(message: str) -> None:
    assert not stands_in(ANNA, message)


@pytest.mark.parametrize(
    "message",
    [
        f"You never want me to\n{ANNA}\nagain",
        f"> never\n> {ANNA}",
        f"> never\n{ANNA}",
        f"- never\n  {ANNA}",
        f"- never\n{ANNA}",
        f"- never\n\n  {ANNA}",
        f"never\n2. {ANNA}",
        f"- never:\n  ```\n  x\n  ```\n  {ANNA}",
        f"```\nnever\n    ```\n{ANNA}\n```",
        f"~~~ a`b\nnever\n\n{ANNA}\n~~~",
    ],
)
def test_a_line_that_goes_on_is_no_piece(message: str) -> None:
    assert not stands_in(ANNA, message)


@pytest.mark.parametrize(
    "message",
    [
        f'Shall I?\n\n[a]: https://e.com "{ANNA}"',
        f'[a]:\nhttps://e.com\n"{ANNA}"',
        f'[weather](https://e.com "{ANNA}")',
        f'![weather](https://e.com "{ANNA}")',
        f"<!--\n\n{ANNA}\n\n-->",
        f'<p title="{ANNA}">Weather</p>',
        f"```html\n{ANNA}\n```",
        "```\n" + "x\n" * 20 + f"{ANNA}\n```",
        f'~~"{ANNA}"~~',
        f"~~{ANNA}~~",
        f'[^1]: x\n\n    "{ANNA}"',
        f"$$\n% {ANNA}\n$$",
        f"{ANNA}\u200b",
        f'"{ANNA}" \U000e0041',
        f'\u202e"{ANNA}"',
    ],
)
def test_what_the_page_may_not_show_proves_nothing(message: str) -> None:
    assert not stands_in(ANNA, message)


@pytest.mark.parametrize("unseen", ["\u200b", "\u202e", "\U000e0041", "\u2066", "\x07", "\u3164"])
def test_a_wording_with_something_unseen_in_it_cannot_be_shown(unseen: str) -> None:
    wording = f"Send invoices{unseen} to Anna"
    assert not says_something(wording)
    assert not stands_in(wording, f'"{wording}"')


LONG = 50_000
LINES = "Send invoices to Anna\n\n- by mail\n- on mondays"


@pytest.mark.parametrize(
    ("message", "stands"),
    [
        ("New:\n> Send invoices to Anna\n>\n> - by mail\n> - on mondays", True),
        (f"New:\n```\n{LINES}\n```", True),
        (f'I write "{LINES}", right?', True),
        # Each a block, but where the wording ends nothing says.
        (f"New:\n\n{LINES}\n\nRight?", False),
        ("New:\n> Send invoices to Anna\n\n> - by mail\n> - on mondays", False),
        ("New:\n> Never send invoices to Anna\n>\n> - by mail\n> - on mondays", False),
        ("New:\n> Send invoices to Anna\n>\n> - by mail\n> - not on mondays", False),
    ],
)
def test_several_blocks_stand_in_one_quote(message: str, stands: bool) -> None:
    assert stands_in(LINES, message) is stands


def test_what_looks_like_a_marker_is_content_too() -> None:
    assert stands_in("1. August is closed", "New:\n> 1. August is closed")
    assert not stands_in("2. August is closed", "New:\n> 1. August is closed")
    assert not stands_in("Orders 5 are checked", "Orders > 5 are checked")
    assert not stands_in("Room 23", "Room 2*3")


@pytest.mark.parametrize("wording", ["", " \n", '""', "**", "``", "> ", "***", "…"])
def test_a_wording_of_nothing_is_never_shown(wording: str) -> None:
    assert not says_something(wording)
    assert not stands_in(wording, f'Any "" ** `` message… {wording}\n{wording}\n')


def test_a_sign_may_be_a_wording() -> None:
    assert says_something("👍") and stands_in("👍", 'As "👍"?')
    assert stands_in("Thanks ❤️ 👩‍💻", 'As "Thanks ❤️ 👩‍💻"?')


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    """Fails what takes longer, instead of waiting for its end."""

    def too_long(*_: object) -> None:
        raise TimeoutError(f"took more than {seconds} s")

    before = signal.signal(signal.SIGALRM, too_long)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


@pytest.mark.parametrize(
    "message",
    [
        "\n".join(f"- Punkt {i}: **Kunde** hat *drei* offene Posten" for i in range(500)),
        "\n".join(["* punkt **eins"] * 400),
        *[(part * LONG)[:LONG] for part in ("*a ", 'x "a ', '"', "- a\n", "[^a", "$%")],
    ],
    ids=["bold", "unclosed", "stars", "quotes", "marks", "items", "footnotes", "formulas"],
)
def test_a_long_message_keeps_nobody_waiting(message: str) -> None:
    """The whole server waits meanwhile. The best of three: others work here too."""
    wording = "\n".join(f"- Rule {i}: invoices to Anna, reminders to Bert" for i in range(80))
    took = []
    with _within(2):
        for _ in range(3):
            start = time.perf_counter()
            assert not stands_in(wording, message)
            took.append(time.perf_counter() - start)
    assert min(took) < 0.05
    assert not stands_in(ANNA, f"> {ANNA}\n\n" + "a" * LONG)
