"""What a messenger shows of an approval: nothing hidden, nothing that looks like oc8's own."""

from __future__ import annotations

import dataclasses
import datetime as dt
import random
import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from oc8.channels.notice import ApprovalNotice, ChannelDecision, NoticeField, NoticeOption
from oc8.channels.shown import (
    button_options,
    button_title,
    clean,
    free_text,
    one_line,
    visible,
)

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
        ("5+\ufe0f5", "5+[U+FE0F]5"),
        ("a\ufe0f\u200db", "a[U+FE0F][U+200D]b"),
        ("\u00a9\u200d\u00a9", "\u00a9[U+200D]\u00a9"),
        ("a\u2065\ufff0\U000e0080", "a[U+2065][U+FFF0][U+E0080]"),
        # A mark of direction that may turn what stands beside it.
        ("\u05e9\u05dc! \u200f100-200", "\u05e9\u05dc! [U+200F]100-200"),
        ("\u0627\u200f12-34", "\u0627[U+200F]12-34"),
        ("abc\u200e", "abc[U+200E]"),
        ("\u0e01\u200bA", "\u0e01[U+200B]A"),
        ("a" + "\n" * 300 + "b", "a\n[300 line breaks]\nb"),
        ("a\n \n\t\n\nb", "a\n[4 line breaks]\nb"),
        ("a\n\n\nb", "a\n\n\nb"),
        ("a" + " " * 80 + "b", "a[80 spaces]b"),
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
        "\u05e9\u05dc\u05d5\u05dd\u200f 100",  # Hebrew
        "\u061c\u0633\u0644\u0627\u0645 \u200f\u0633",  # Arabic
        "\u0e2a\u0e27\u0e31\u0e2a\u200b\u0e14\u0e35",  # Thai
        "\u303d\ufe0f \u00a9\ufe0f \U0001f642\u200d\u2194\ufe0f",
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


@pytest.mark.parametrize(
    "label",
    [
        "\u13a1eject",  # Cherokee R
        "\u13a1\u13ac\u13ab\u13ac\u13df\u13a2",  # all of it Cherokee
        "\u0280\u1d07\u1d0a\u1d07\u1d04\u1d1b",  # small capitals
        "\u13dap\u00e4ter",  # Cherokee in another word
        "\u029fater",  # a small capital in another word
        "\u211deject",  # letter-like
        "\u2112ater",  # letter-like
        "\U0001d40bater",  # mathematical
        "\u1d38ater",  # raised
        "\uff2cater",  # wide
        "L\u0251ter",  # phonetic
        "L\u217d",  # a Roman numeral
        "La\u0665er",  # an Arabic digit
        "L\u0338ater",  # struck through
        "Rej\u00e9ct",  # accent
        "\u024ce\u0249ect",  # strokes
        "Rej\u0435ct",  # a Cyrillic letter
        "\u0433\u0435\u0458\u0435\u0441\u0442",  # all of it Cyrillic
        "\u0410\u0420\u0420\u0413\u041e\u0474\u0415",  # all of it Cyrillic
        "\u0501\u0435\u043d\u0443",  # all of it Cyrillic
        "AbIehnen",  # a capital I for an l
        "Appr0ve",  # a zero
        "Decl1ned",  # a one
        "Dec\u4e28ine",  # a Chinese stroke
        "Refus\u00e9",  # French
        "Zurueckweisen",  # without umlaut
        "Rechazar!",  # Spanish
        "Afvis",  # Danish
        "Afwijzen",  # Dutch
        "\U0001f161eject",  # a letter in a circle
        "\U0001f1f7eject",  # half a flag
        "\u00aeeject",  # a trade mark sign
        "D\u20acny",  # a currency sign
        "Dec|ine",
        "@pprove",
        "Rej3ct",
        "4blehnen",
    ],
)
def test_no_letter_passes_for_another(label: str) -> None:
    other = NoticeOption("b", "Half")
    assert button_options([NoticeOption("a", label), other]) == (other,)


@pytest.mark.parametrize(
    "label",
    [
        "Sp\u00e4ter pr\u00fcfen",  # German
        "Gr\u00f6\u00dfe \u00e4ndern, 5 \u20ac",  # German
        "Diff\u00e9rer d\u2019une semaine",  # French
        "\u00c7a va, n\u00b0 2",  # French
        "Senere p\u00e5 \u00e5ret, tak",  # Danish
        "P\u00f3\u017aniej, dzi\u0119kuj\u0119",  # Polish
        "\u0110\u1ec3 sau, c\u1ea3m \u01a1n",  # Vietnamese
        "\u041e\u0442\u043a\u043b\u043e\u043d\u0438\u0442\u044c",  # Russian
        "\u0414\u0430, \u043e\u043f\u043b\u0430\u0442\u0438\u0442\u044c 100 \u20ac",  # Russian
        "\u0391\u03c1\u03b3\u03cc\u03c4\u03b5\u03c1\u03b1",  # Greek
        "\u039d\u03b1\u03b9, \u03c0\u03bb\u03ae\u03c1\u03c9\u03c3\u03b5",  # Greek
        "\u0627\u062f\u0641\u0639 \u0627\u0644\u0622\u0646",  # Arabic
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645 \u06f5",  # Persian
        "\u0939\u093e\u0901",  # Hindi
        "\u092d\u0941\u0917\u0924\u093e\u0928 \u0915\u0930\u0947\u0902",  # Hindi
        "\u5f8c\u3067\u78ba\u8a8d\u3059\u308b",  # Japanese
        "PDF\u3092\u9001\u308b\u3001\u69d8\u3005",  # Japanese
        "\u30c7\u30fc\u30bf\u3092\u6d88\u3059",  # Japanese
        "\ub098\uc911\uc5d0 PDF \ud655\uc778",  # Korean
        "\u7a0d\u540e",  # Chinese
        "\u0e44\u0e21\u0e48\u0e43\u0e0a\u0e48\u0e15\u0e2d\u0e19\u0e19\u0e35\u0e49",  # Thai
        "Reject the first",  # English
        "\U0001f1e9\U0001f1ea Deutsch, 2x, 5 \u20ac",  # a whole flag
        "5 \u20ac now",  # a number that is none of ours
        "3.5 percent",
        "3-day pause",
        "1. Mai",
        "2) Later",
        "5 (five) items",
        "\u00c6ndre, G\u00f8r det",  # Danish
        "Stra\u00dfe, \u0153uvre",
    ],
)
def test_an_ordinary_label_keeps_its_button(label: str) -> None:
    options = [NoticeOption("a", label), NoticeOption("b", "Half")]
    assert button_options(options) == tuple(options)
    cleaned = clean(dataclasses.replace(_full(), options=tuple(options)))
    assert button_options(cleaned.options) == tuple(options)


def test_words_that_differ_in_their_marks_are_two_answers() -> None:
    hindi = [NoticeOption("a", "\u0915\u093e"), NoticeOption("b", "\u0915\u0940")]
    assert button_options(hindi) == tuple(hindi)


def test_our_words_are_known_in_every_language_that_ships() -> None:
    catalogs = sorted((Path(__file__).resolve().parents[3] / "i18n").glob("*.po"))
    assert catalogs
    for catalog in catalogs:
        said = dict(re.findall(r'^msgid "(.+)"\nmsgstr "(.+)"$', catalog.read_text(), re.M))
        for ours in ("Approve", "Approved", "Reject", "Rejected"):
            assert button_options([NoticeOption("a", said[ours])]) == (), (catalog.name, ours)
    for ours in ("Zustimmen", "Zugestimmt", "Freigeben", "Freigegeben", "Ablehnen", "Abgelehnt"):
        assert button_options([NoticeOption("a", ours)]) == ()


@pytest.mark.parametrize(
    "label",
    [
        "\u01a6eject",  # yr
        "R\u0190ject",  # open e
        "\u0245pprove",  # turned v
        "\u2705 2",
        "\u2705 2 \u00b7 Later",
        "  \u2714\ufe0f Later",
        "\u2716\ufe0f Later",
        "2 \u00b7 Later",
        "2\ufe0f\u20e3 Later",
        "\u200b2\u00b7Later",
        "\u274c Later",
    ],
)
def test_no_label_imitates_what_a_button_begins_with(label: str) -> None:
    other = NoticeOption("b", "Half")
    options = (NoticeOption("a", label), other)
    assert button_options(options) == (other,)
    cleaned = clean(dataclasses.replace(_full(), options=options))
    assert button_options(cleaned.options) == (other,)


@pytest.mark.parametrize(
    ("one", "two"),
    [
        ("Plan I", "Plan l"),
        ("Refund 100", "Refund 1OO"),
        ("Pay", "\u0420\u0430\u0443"),
        ("-5 %", "\u22125 %"),
    ],
)
def test_answers_that_only_look_alike_are_no_buttons(one: str, two: str) -> None:
    other = NoticeOption("c", "Half")
    assert button_options([NoticeOption("a", one), NoticeOption("b", two), other]) == (other,)


def test_a_sign_before_a_number_makes_another_answer() -> None:
    options = (NoticeOption("a", "-5 %"), NoticeOption("b", "+5 %"))
    assert button_options(options) == options


def test_a_button_says_that_it_approves_whatever_its_label_looks_like() -> None:
    assert button_title(2, NoticeOption("a", "\u2200blehnen")) == "\u2705 2 \u00b7 \u2200blehnen"


def test_what_fills_a_newsletter_is_left_out_of_words_and_shown_in_values() -> None:
    assert free_text("\ufeffNews" + " \u034f\u200c\u00ad" * 3 + " today") == "News    today"
    assert free_text("pay\u200bpal re\u00adfund") == "pay[U+200B]pal re[U+00AD]fund"
    assert visible("a \u200b b") == "a [U+200B] b"


def test_cleaning_twice_changes_nothing_more() -> None:
    dice = random.Random(7)
    signs = [
        *"a1 \n\t\r|+#",
        *"\u200b\u200c\u200d\u200e\u200f\u061c\u202e\u2060\ufeff\u00ad\u034f\ufe0e\ufe0f\u20e3",
        *"\u05e9\u0627\u0633\u0660\u0e01\u0e33\u1780\u17b4\u0915\u094d\u845b\U000e0100\u2502",
        *"\u00a9\u2764\U0001f469\U0001f3fd\u2194\u303d\u3164\u2028\x85\x1c\U000e0067\U000e007f",
        "\n\n\n",
        " " * 11,
        "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f",
    ]
    for _ in range(20_000):
        text = "".join(dice.choices(signs, k=dice.randint(1, 12)))
        for how in (visible, one_line, free_text, lambda given: free_text(one_line(given))):
            assert how(how(text)) == how(text), ascii(text)
