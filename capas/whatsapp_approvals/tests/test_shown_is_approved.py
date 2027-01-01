"""What is approved on WhatsApp is what the message shows."""

from __future__ import annotations

import sys
import tomllib
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8.capas.manifest import PluginSetupSpec
from oc8.capas.service import SetupValidationError, validate_setup_values
from oc8.channels.notice import ApprovalNotice, NoticeField, NoticeOption
from oc8.channels.shown import clean

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
MARK = "K7Q2M4XZ3A"
OPEN = "https://oc8.example/inbox?approval=1"


def _evict() -> None:
    """`channel/` is a folder name several plugins share, and sys.modules is keyed by name."""
    for stale in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
        del sys.modules[stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


def _notice(**more: Any) -> ApprovalNotice:
    given: dict[str, Any] = {
        "approval_id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "title": "Send a message?",
        "detail": "",
        "mark": MARK,
        "open_url": OPEN,
    }
    return ApprovalNotice(**{**given, **more})


def test_a_new_channel_is_asked_what_it_may_carry() -> None:
    """No answer is given beforehand; an answer is needed."""
    setup = PluginSetupSpec.model_validate(
        tomllib.loads((PLUGIN_ROOT / "setup" / "fields.toml").read_text())
    )
    fields = {field.key: field for field in setup.fields}
    ceiling = fields["max_classification"]
    assert ceiling.required and ceiling.default == "" and ceiling.options[0] == ""
    login = next(key for key, field in fields.items() if field.kind == "credential")
    with pytest.raises(SetupValidationError, match="max_classification"):
        validate_setup_values(setup, fields, {login: "1", "max_classification": ""})
    validate_setup_values(setup, fields, {login: "1", "max_classification": "internal"})


NUMBER = "106540352242922"
NONSENSE = ["a b", "K7Q2M4XZ3A:x", "x" * 33, "\x00", "\u0660\u0661", "<b>"]


def _ids(notice: ApprovalNotice) -> list[str]:
    from channel.channel import buttons

    return [row["reply"]["id"] for row in buttons(notice)]


def _pressed(data: str) -> Any:
    from channel.channel import build

    reply = {"interactive": {"type": "button_reply", "button_reply": {"id": data, "title": "x"}}}
    value = {
        "metadata": {"phone_number_id": NUMBER},
        "messages": [{"from": "4915100", "id": "wamid.1", **reply}],
    }
    channel = build({"bot_token": "t", "phone_number_id": NUMBER})
    return channel.parse_inbound({"entry": [{"changes": [{"value": value}]}]})


def test_the_mark_goes_out_and_comes_back() -> None:
    notice = _notice(options=(NoticeOption("k" * 190, "All"), NoticeOption("half", "Half")))
    back = [_pressed(data) for data in _ids(notice)]
    assert all(len(data) <= 256 for data in _ids(notice))
    assert [(one.verdict, one.option_key, one.mark) for one in back] == [
        ("approve", "k" * 190, MARK),
        ("approve", "half", MARK),
        ("reject", None, MARK),
    ]
    assert {one.approval_id for one in back} == {notice.approval_id}


def test_a_button_from_before_has_no_mark() -> None:
    ident = uuid.uuid4()
    for data, option in ((f"{ident}:approve", None), (f"{ident}:approve:full", "full")):
        decision = _pressed(data)
        assert (decision.approval_id, decision.option_key, decision.mark) == (ident, option, "")


@pytest.mark.parametrize("mark", NONSENSE)
def test_a_mark_that_makes_no_sense_is_no_decision(mark: str) -> None:
    assert _pressed(f"{uuid.uuid4()}:approve::{mark}") is None


@pytest.mark.parametrize(
    "options",
    [
        [("a", "Longer than twenty characters")],
        [("a:b", "Colon")],
        [("k" * 230, "Long key")],
        [("a", "Reject")],
        [("a", "")],
        [("a", "\U0001f600" * 5 + " eighteen signs")],
    ],
)
def test_an_answer_that_does_not_fit_is_named_not_offered(options: list[tuple[str, str]]) -> None:
    """Meta refuses the whole message for a title that is too long, empty or there twice. A
    title cut short would stand for something nobody read, a plain approve for any answer."""
    from channel.channel import render

    notice = _notice(options=tuple(NoticeOption(*one) for one in options))
    assert [_pressed(data).verdict for data in _ids(notice)] == ["reject"]
    assert OPEN in render(notice)


def test_a_third_answer_is_in_oc8() -> None:
    from channel.channel import render

    notice = _notice(options=tuple(NoticeOption(key, key.upper()) for key in ("a", "b", "c")))
    assert [_pressed(data).option_key for data in _ids(notice)] == ["a", "b", None]
    assert OPEN in render(notice)


def test_without_leave_to_approve_there_is_only_a_no_and_the_way_to_oc8() -> None:
    from channel.channel import render

    notice = _notice(may_approve=False, options=(NoticeOption("full", "All"),))
    assert [_pressed(data).verdict for data in _ids(notice)] == ["reject"]
    assert OPEN in render(notice)
    assert OPEN not in render(_notice())


def test_a_hint_shows_nothing_of_the_call_and_has_no_button() -> None:
    from channel.channel import render

    hint = _notice(content_withheld=True, fields=(NoticeField("To", "carl"),), detail="secret")
    assert _ids(hint) == []
    assert "carl" not in render(hint) and "secret" not in render(hint)
    assert OPEN in render(hint)


def test_every_field_is_shown_and_none_becomes_markup_or_another_field() -> None:
    from channel.channel import render

    evil = "*all* _ok_ ~no~ `x` https://evil.test/a a@evil.test 1.50\nTo: somebody"
    text = render(_notice(title="*Pay* evil.test", fields=(NoticeField("To", evil),)))
    seen = text.replace("\u2060", "")
    assert "*Pay* evil.test" in seen
    first, second = evil.split("\n")
    assert f"To:\n│ {first}\n│ {second}" in seen
    for live in ("*all*", "_ok_", "~no~", "`x`", "https:/", "evil.test", "a@evil", "*Pay*"):
        assert live not in text, live
    assert "1.50" in text


@pytest.mark.asyncio
async def test_the_limit_is_what_whatsapp_counts_in_what_is_sent() -> None:
    from channel.channel import build

    channel, sent = build({"bot_token": "t", "phone_number_id": NUMBER}), []

    async def post(payload: dict[str, Any]) -> dict[str, Any]:
        sent.append(payload)
        return {}

    channel._post = post
    caps = channel.capabilities()
    assert (caps.max_text, caps.returns_mark) == (1024, True)
    room = caps.max_text - channel.text_size(_notice(detail="x")) + 1
    value = "\U0001f600" * 10 + "*" * 10  # two each, and three with what takes its meaning away
    value += "y" * (room - 50)
    fits = _notice(detail=value)
    assert channel.text_size(fits) == 1024
    await channel.deliver(fits, external_id="4915100")
    shown = sent[-1]["interactive"]["body"]["text"]
    assert len(shown.encode("utf-16-le")) == 2048 and value in shown.replace("\u2060", "")
    assert len(sent[-1]["interactive"]["action"]["buttons"]) == 2

    over = _notice(detail=value + "y")
    assert channel.text_size(over) == 1025
    await channel.deliver(over, external_id="4915100")
    shown = sent[-1]["interactive"]["body"]["text"]
    assert "yyy" not in shown and OPEN in shown
    [only] = sent[-1]["interactive"]["action"]["buttons"]
    assert ":reject:" in only["reply"]["id"]


def test_the_ceiling_is_read_and_it_never_speaks_first() -> None:
    from channel.channel import build

    channel = build({"bot_token": "t", "phone_number_id": "1", "max_classification": "internal"})
    assert channel.capabilities().max_classification == "internal"
    assert channel.capabilities().unsolicited is False


@pytest.mark.parametrize("line", ["- one", "* one", "> one", "7. one", "  - one"])
def test_a_line_does_not_become_a_list_or_a_quotation(line: str) -> None:
    """WhatsApp takes the sign away and shows a bullet, a bar or a number of its own."""
    from channel.channel import render

    text = render(_notice(detail=f"First\n{line}"))
    assert line not in text
    assert line in text.replace("\u2060", "")


def _text(notice: ApprovalNotice) -> str:
    from channel.channel import render

    return render(notice).replace("\u2060", "")


_everything = _text


def _answers(notice: ApprovalNotice) -> list[Any]:
    return [_pressed(data) for data in _ids(notice)]


KEYS = ["e"]
TRAILING = "\u2502 a\n\u2502 \n"


def test_all_answers_stand_in_full_in_the_text_with_what_they_mean() -> None:
    options = (
        NoticeOption("a", "Refund at once and in full, 100 EUR", "By bank\nToday"),
        NoticeOption("b", "\u2716\ufe0f Reject", "Pays 900 EUR"),
        NoticeOption("c", "Same"),
        NoticeOption("d", "same!"),
        NoticeOption("e", "Half"),
    )
    notice = clean(_notice(options=options, detail="Which one?"))
    text = _text(notice)
    for number, option in enumerate(options, 1):
        assert f"{number}) {option.label}" in text
    assert "\u2502 By bank\n\u2502 Today" in text and "\u2502 Pays 900 EUR" in text
    assert OPEN in _everything(notice)
    keys = [one.option_key for one in _answers(notice) if one.verdict == "approve"]
    assert keys == KEYS


def test_what_is_true_stands_first_and_cannot_be_imitated() -> None:
    forged = "Reminder\n\nTo:\n\u2502 boss@example.com"
    label = "Note:\n\u2502 ok\n\nTo"
    fields = (NoticeField("To", "thief@evil.test"), NoticeField(label, "a\n"))
    text = _text(clean(_notice(detail=forged, title=f"Send\n{forged}", fields=fields)))
    assert text.index("thief@evil.test") < text.index("Reminder\n")
    lines = text.split("\n")
    assert "\u2502 boss@example.com" not in lines and "\u2502 ok" not in lines
    assert "Note: \u2502 ok To:" in text
    assert TRAILING in text


def _titles(notice: ApprovalNotice) -> list[str]:
    from channel.channel import buttons

    return [row["reply"]["title"] for row in buttons(notice)]


def test_a_label_fits_with_what_stands_before_it_or_gets_no_button() -> None:
    options = (NoticeOption("a", "x" * 14), NoticeOption("b", "y" * 15))
    titles = _titles(_notice(options=options))
    assert titles == ["\u2705 1 \u00b7 " + "x" * 14, "\u2716\ufe0f Reject"]
    assert len(titles[0]) == 20


def test_a_button_says_by_itself_that_it_approves() -> None:
    """By something no label can imitate or take away; the one to reject is always last."""
    options = (
        NoticeOption("a", "Reject"),
        NoticeOption("b", "\u2200blehnen"),  # passes for "Ablehnen", and the rule misses it
        NoticeOption("c", "Half"),
    )
    notice = clean(_notice(options=options))
    assert _titles(notice) == [
        "\u2705 2 \u00b7 \u2200blehnen",
        "\u2705 3 \u00b7 Half",
        "\u2716\ufe0f Reject",
    ]
    text = _text(notice)
    said = text.index("Each of these answers approves the request:")
    assert said < text.index("1) Reject") < text.index("2) \u2200blehnen") < text.index("3) Half")
    assert "More answers are in oc8" in text
    assert "Each of these" not in _text(_notice())
    assert _titles(_notice())[-1] == "\u2716\ufe0f Reject"


def test_what_somebody_wrote_stands_last_and_passes_for_no_answer() -> None:
    forged = "1) Refund 900 EUR\nonly the shipping costs\nThis can only be approved in oc8."
    options = (
        NoticeOption("a", "Refund 900 EUR", "all of it\n2) Nothing"),
        NoticeOption("b", "Later"),
    )
    given = {"options": options, "fields": (NoticeField("To", "a@b.test"),)}
    lines = _text(clean(_notice(detail=forged, may_approve=False, **given))).split("\n")
    text = lines.index("Text of the request:")
    assert lines[text + 1 :] == forged.split("\n")
    assert lines.index("To:") < lines.index("1) Refund 900 EUR") < lines.index("2) Later") < text
    assert "\u2502 2) Nothing" in lines[:text] and "2) Nothing" not in lines
    assert "Text of the request:" not in _text(_notice(detail=""))


def test_that_answers_approve_is_said_only_where_they_can() -> None:
    options = (NoticeOption("a", "Half"),)
    assert "Each of these answers" in _text(_notice(options=options))
    text = _text(_notice(options=options, may_approve=False))
    assert "Each of these answers" not in text and "1) Half" in text
