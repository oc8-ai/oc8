"""Whether a wording stood in what the person was shown, as a piece of its own."""

from __future__ import annotations

import pytest

from oc8.copilot.wording import says_something, stands_in

ANNA = "Send invoices to Anna"


@pytest.mark.parametrize(
    "message",
    [
        f'I would write "{ANNA}". Is that right?',
        f"Ich schreibe dann „{ANNA}“, ja?",
        f"I would write “{ANNA}”?",
        f"J'écris « {ANNA} » ?",
        f"Ich schreibe »{ANNA}«.",
        f"I would write `{ANNA}`.",
        f'New: "{ANNA}."',
        f"New: **{ANNA}**",
        f"**New:** **{ANNA}**",
        f"This one:\n**{ANNA}**\nIs that right?",
        f'I would write "**{ANNA}**".',
        f"The change:\n- Send none\n- {ANNA}\n",
        f"The change:\n1. {ANNA}\n2. Send none",
        f"The change:\n* **{ANNA}**",
        f"New:\n> {ANNA}\n\nRight?",
        f"New:\n> **{ANNA}**",
        f"New:\n```\n{ANNA}\n```",
        f"New:\n  {ANNA.upper()}  \nRight?",
    ],
)
def test_a_whole_piece_counts(message: str) -> None:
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
        f'"{ANNA} and Bert"',
        f"**{ANNA}** and Bert",
        f"{ANNA}'s brother",
        f'"{ANNA}…"',
        f"{ANNA}...",
        "Shall I change it?",
        "",
    ],
)
def test_a_part_of_a_longer_one_does_not(message: str) -> None:
    assert not stands_in(ANNA, message)


LINES = "Send invoices to Anna\n\n- by mail\n- on mondays"


@pytest.mark.parametrize(
    ("message", "stands"),
    [
        (f"New:\n\n{LINES}\n\nRight?", True),
        ("New:\n> Send invoices to Anna\n>\n> - by mail\n> - on mondays", True),
        (f'I write "{LINES}", right?', True),
        ("New:\nSend invoices to Anna\n- by mail\n- not on mondays", False),
        ("New:\nSend invoices to Anna\n- by mail\nand\n- on mondays", False),
        ("New:\nSend invoices to Anna\n- by mail", False),
        ("New:\nNever send invoices to Anna\n- by mail\n- on mondays", False),
    ],
)
def test_several_lines_count_as_a_run_of_whole_ones(message: str, stands: bool) -> None:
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
