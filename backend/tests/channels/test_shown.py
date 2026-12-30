"""What a messenger shows of an approval: nothing hidden, nothing that looks like oc8's own."""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
import uuid
from pathlib import Path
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
        "1\ufe0f\u20e3 First",  # a keycap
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
