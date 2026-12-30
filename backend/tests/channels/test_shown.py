"""What a messenger shows of an approval: nothing hidden, nothing that looks like oc8's own."""

from __future__ import annotations

import dataclasses
import datetime as dt
import uuid
from typing import Any

import pytest

from oc8.channels.notice import ApprovalNotice, ChannelDecision, NoticeField, NoticeOption
from oc8.channels.shown import button_options, clean, free_text, one_line, visible

#: Fields that say nothing of what a request is about. A new field is either here or empty
#: in what somebody gets who may not read the request.
HARMLESS = {
    "approval_id",
    "tenant_id",
    "title",  # `without_content` gives another one; a hint keeps it
    "expires_at",
    "classification",
    "content_withheld",
    "open_url",
}


def _full() -> ApprovalNotice:
    return ApprovalNotice(
        approval_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        title="Pay",
        detail="An invoice",
        amount_text="5 EUR",
        options=(NoticeOption("a", "All", "At once"),),
        expires_at=dt.datetime(2027, 1, 1, tzinfo=dt.UTC),
        classification="confidential",
        record_url="https://crm.example/1",
        hint="Let it",
        hint_url="https://oc8.example/a",
        fields=(NoticeField("To", "carl"),),
        mark="K7Q2M4XZ3A",
        open_url="https://oc8.example/1",
    )


def test_who_may_not_read_a_request_gets_nothing_of_it() -> None:
    full = _full()
    for given in (full.redacted(), full.without_content("Something waits")):
        assert given.may_approve is False
        for field in dataclasses.fields(ApprovalNotice):
            if field.name in HARMLESS or field.name == "may_approve":
                continue
            assert getattr(full, field.name), f"fill {field.name} in this test"
            assert not getattr(given, field.name), f"{field.name} is still there"
    assert full.without_content("Something waits").title == "Something waits"


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("5\u202e001 EUR", "5[U+202E]001 EUR"),
        ("pay\u200bpal", "pay[U+200B]pal"),
        ("a\u200db", "a[U+200D]b"),
        ("a\ufe0fb", "a[U+FE0F]b"),
        ("a\u3164b", "a[U+3164]b"),
        ("a\x00b\x1b", "a[U+0000]b[U+001B]"),
        ("a\ud800", "a[U+D800]"),
        ("a\u2028b\x85c", "a[U+2028]b[U+0085]c"),
        ("\U0001f3f4\U000e0068\U000e0069\U000e007f", None),
        ("a\r\nb\rc\n", "a\nb\nc\n"),
    ],
)
def test_what_cannot_be_seen_is_shown(given: str, shown: str | None) -> None:
    said = visible(given)
    assert said == shown if shown is not None else "[U+E0068]" in said
    assert visible(said) == said
    said.encode()


@pytest.mark.parametrize(
    "text",
    [
        "\U0001f469\u200d\u2695\ufe0f and \U0001f468\u200d\U0001f469\u200d\U0001f467",
        "\u2764\ufe0f 1\ufe0f\u20e3 \u2139\ufe0f \U0001f44d\U0001f3fd \U0001f1e9\U0001f1ea",
        "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",  # Persian
        "\u0915\u094d\u200d\u0937",  # Hindi
        "\u845b\U000e0100",  # a form of a Chinese character
        "Gr\u00fc\u00dfe\tan\u00a0alle\nzweite Zeile",
    ],
)
def test_what_belongs_there_stays(text: str) -> None:
    assert visible(text) == text


def test_no_words_look_like_a_field() -> None:
    forged = "Reminder\n\nTo:\n\u2502 boss@example.com\n  \uff5c x\n| a | b |"
    cleaned = free_text(forged)
    assert not [
        line for line in cleaned.split("\n") if line.strip()[:1] in "\u2502\uff5c|" and line
    ]
    assert "\u00b7 \u2502 boss@example.com" in cleaned
    assert free_text(cleaned) == cleaned
    assert one_line("Note:\n\u2502 ok\n\nTo") == "Note: \u2502 ok To"


def test_every_text_of_a_notice_is_cleaned() -> None:
    evil = "\u2502 x\u202e\ny"
    notice = dataclasses.replace(
        _full(),
        title=evil,
        detail=evil,
        amount_text=evil,
        hint=evil,
        record_url="https://a.test/\n\u2502 x\u202e",
        hint_url="https://a.test/\n\u2502 x\u202e",
        options=(NoticeOption("k\u202e", evil, evil),),
        fields=(NoticeField(evil, evil),),
    )
    cleaned = clean(notice)
    assert clean(cleaned) == cleaned
    [option], [field] = cleaned.options, cleaned.fields
    # The key goes back to core as it is, and is not shown.
    assert option.key == "k\u202e"
    line, words, value = (
        "\u00b7 \u2502 x[U+202E] y",
        "\u00b7 \u2502 x[U+202E]\ny",
        "\u2502 x[U+202E]\ny",
    )
    assert (cleaned.title, cleaned.amount_text, field.label) == (line, line, line)
    assert (cleaned.detail, cleaned.hint) == (words, words)
    assert (field.value, option.detail) == (value, value)
    assert option.label == "\u2502 x[U+202E] y"
    shown: list[Any] = [
        getattr(cleaned, f.name) for f in dataclasses.fields(cleaned) if f.name != "options"
    ]
    assert "\u202e" not in "".join(map(str, shown))
    assert "\n" not in cleaned.record_url + cleaned.hint_url


@pytest.mark.parametrize(
    "label",
    [
        "\u2716\ufe0f Reject",
        "REJECT!",
        "a p p r o v e",
        "Ab\u200blehnen",
        "Ablehnen",
        "\u2705 Freigeben",
        "Zuru\u0308ckweisen",
        "R\u0435ject",  # a Cyrillic letter
        "\uff32eject",
        "\U0001f44d",
        "",
        "x" * 65,
    ],
)
def test_no_answer_passes_for_a_button_of_oc8(label: str) -> None:
    other = NoticeOption("b", "Half")
    assert button_options([NoticeOption("a", label), other]) == (other,)
    cleaned = clean(dataclasses.replace(_full(), options=(NoticeOption("a", label), other)))
    assert [option.key for option in button_options(cleaned.options)] == ["b"]


def test_answers_that_read_the_same_are_no_buttons() -> None:
    options = [
        NoticeOption("a", "Same"),
        NoticeOption("b", "same!"),
        NoticeOption("c", "Other"),
    ]
    assert button_options(options) == (options[2],)
    fine = [NoticeOption("a", "Reject the first"), NoticeOption("b", "\u041d\u0435\u0442")]
    assert button_options(fine) == tuple(fine)


def test_a_place_is_not_taken_for_a_key() -> None:
    decision = ChannelDecision(approval_id=uuid.uuid4(), verdict="approve")
    assert decision.option_index is None
