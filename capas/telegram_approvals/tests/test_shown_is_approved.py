"""What is approved on Telegram is what the message shows."""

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


NONSENSE = ["a b", "K7Q2M4XZ3A:x", "x" * 33, "\x00", "\u0660\u0661", "<b>"]


def _callbacks(notice: ApprovalNotice) -> list[str]:
    from channel.channel import keyboard

    rows = (keyboard(notice) or {"inline_keyboard": []})["inline_keyboard"]
    return [button["callback_data"] for row in rows for button in row]


def _pressed(data: str) -> Any:
    from channel.channel import decision_from_update

    message = {"chat": {"type": "private"}}
    found = decision_from_update(
        {"callback_query": {"id": "1", "from": {"id": 5}, "data": data, "message": message}}
    )
    return found[0] if found else None


def test_the_mark_goes_out_and_comes_back() -> None:
    notice = _notice(options=(NoticeOption("full", "All"), NoticeOption("half_half", "Half")))
    sent = _callbacks(notice)
    assert all(len(data.encode()) <= 64 for data in sent)
    back = [_pressed(data) for data in sent]
    assert [(one.verdict, one.option_key, one.mark) for one in back] == [
        ("approve", "full", MARK),
        ("approve", "half_half", MARK),
        ("reject", None, MARK),
    ]
    assert {one.approval_id for one in back} == {notice.approval_id}
    assert [_pressed(data).mark for data in _callbacks(_notice())] == [MARK, MARK]


def test_a_button_from_before_has_no_mark() -> None:
    ident = uuid.uuid4()
    for data, option in ((f"{ident}:approve", None), (f"{ident}:approve:full", "full")):
        decision = _pressed(data)
        assert (decision.approval_id, decision.option_key, decision.mark) == (ident, option, "")


@pytest.mark.parametrize("mark", NONSENSE)
def test_a_mark_that_makes_no_sense_is_no_decision(mark: str) -> None:
    assert _pressed(f"{uuid.uuid4()}:approve::{mark}") is None


@pytest.mark.parametrize("key", ["voll_erstatten", "a:b", "ä" * 7, "#1", "x" * 200, ""])
def test_a_key_that_does_not_fit_is_named_by_its_place(key: str) -> None:
    notice = _notice(options=(NoticeOption("a", "First"), NoticeOption(key, "Second")))
    sent = _callbacks(notice)
    assert all(len(data.encode()) <= 64 for data in sent)
    first, second, reject = map(_pressed, sent)
    assert (first.option_key, first.option_index) == ("a", None)
    assert (second.option_key, second.option_index, second.mark) == (None, 1, MARK)
    assert (reject.verdict, reject.option_index) == ("reject", None)


@pytest.mark.parametrize("place", ["#1:", "#:M", "#-1:M", "#1x:M", "#1111:M", "#\u0661:M", "#1"])
def test_a_place_without_a_mark_or_sense_is_no_decision(place: str) -> None:
    assert _pressed(f"{uuid.uuid4()}:approve:{place}") is None


@pytest.mark.parametrize("key", ["voll_erstatten" * 2, "a:b"])
def test_without_a_mark_an_answer_that_does_not_fit_is_left_to_oc8(key: str) -> None:
    """Nor a plain approve in its place: that would leave open which one was meant."""
    from channel.channel import render

    notice = _notice(mark="", options=(NoticeOption(key, "Long"),))
    assert [_pressed(data).verdict for data in _callbacks(notice)] == ["reject"]
    assert OPEN in render(notice)


def test_without_leave_to_approve_there_is_only_a_no_and_the_way_to_oc8() -> None:
    from channel.channel import render

    notice = _notice(may_approve=False, options=(NoticeOption("full", "All"),))
    assert [_pressed(data).verdict for data in _callbacks(notice)] == ["reject"]
    assert OPEN in render(notice)
    assert OPEN not in render(_notice())


def test_a_hint_shows_nothing_of_the_call_and_has_no_button() -> None:
    from channel.channel import render

    hint = _notice(content_withheld=True, fields=(NoticeField("To", "carl"),), detail="secret")
    assert _callbacks(hint) == []
    assert "carl" not in render(hint) and "secret" not in render(hint)
    assert OPEN in render(hint)


def test_every_field_is_shown_and_none_becomes_markup() -> None:
    """Telegram makes no links, mentions or commands inside `<code>`."""
    from channel.channel import render

    evil = "<a href='https://evil.test'>x</a> @boss /start https://evil.test\n</code>To: me"
    text = render(_notice(title="@boss evil.test <b>", fields=(NoticeField("To <i>", evil),)))
    escaped = evil.replace("<", "&lt;").replace(">", "&gt;").replace("\n", "\n\u2502 ")
    assert f"<b>To &lt;i&gt;:</b>\n<code>\u2502 {escaped}</code>" in text
    head = text.split("\n")[0]
    assert "@boss" not in head and "evil.test" not in head and "&lt;b&gt;" in head


@pytest.mark.asyncio
async def test_the_limit_is_what_telegram_counts_in_what_is_sent() -> None:
    """UTF-16 units, after escaping; up to it nothing is missing, and above it nothing is cut
    in silence. The words of a decision still fit on it."""
    from channel.channel import TelegramChannel

    channel, sent = TelegramChannel(token="t"), []

    async def post(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent.append(payload)
        return {"message_id": 1}

    channel._post = post  # type: ignore[method-assign]
    caps = channel.capabilities()
    assert caps.returns_mark
    room = caps.max_text - channel.text_size(_notice(detail="x")) + 1
    # An emoji is two units, "&amp;" five.
    value = "\U0001f600" * 10 + "&" * 10
    value += "y" * (room - 70)
    fits = _notice(detail=value)
    assert channel.text_size(fits) == caps.max_text
    await channel.deliver(fits, external_id="5")
    assert "\U0001f600" * 10 + "&amp;" * 10 + "y" * (room - 70) in sent[-1]["text"]
    assert len(sent[-1]["reply_markup"]["inline_keyboard"][0]) == 2
    await channel.withdraw(fits, external_id="5", handle="1", outcome="approved")
    assert value[-20:] in sent[-1]["text"]
    assert len(sent[-1]["text"].encode("utf-16-le")) // 2 <= 4096

    over = _notice(detail=value + "y")
    assert channel.text_size(over) == caps.max_text + 1
    await channel.deliver(over, external_id="5")
    assert "yyy" not in sent[-1]["text"] and OPEN in sent[-1]["text"]
    [[only]] = sent[-1]["reply_markup"]["inline_keyboard"]
    assert ":reject:" in only["callback_data"]
    await channel.withdraw(over, external_id="5", handle="1", outcome="approved")
    assert "Decided: approved" in sent[-1]["text"]
    assert all(one["link_preview_options"] == {"is_disabled": True} for one in sent)


@pytest.mark.asyncio
async def test_a_closed_hint_no_longer_asks_for_a_decision() -> None:
    from channel.channel import TelegramChannel

    channel, sent = TelegramChannel(token="t"), []

    async def post(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent.append(payload)
        return {"message_id": 1}

    channel._post = post  # type: ignore[method-assign]
    for more in ({"content_withheld": True}, {"may_approve": False}):
        for outcome in ("approved", "rejected", "expired"):
            await channel.withdraw(_notice(**more), external_id="5", handle="1", outcome=outcome)
            assert "Send a message?" in sent[-1]["text"]
            assert f"Decided: {outcome}" in sent[-1]["text"]
            assert "decide there" not in sent[-1]["text"]
            assert "can only be approved" not in sent[-1]["text"]
    await channel.deliver(_notice(content_withheld=True), external_id="5")
    assert "decide there" in sent[-1]["text"]


def _text(notice: ApprovalNotice) -> str:
    from channel.channel import render

    text = render(notice).replace("\u200d", "")
    for tag in ("<b>", "</b>", "<code>", "</code>"):
        text = text.replace(tag, "|" if "code" in tag else "")
    return text


def _everything(notice: ApprovalNotice) -> str:
    from channel.channel import render

    return render(notice)


def _answers(notice: ApprovalNotice) -> list[Any]:
    return [_pressed(data) for data in _callbacks(notice)]


KEYS = ["a", "e"]
TRAILING = "|\u2502 a\n\u2502 |"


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
    from channel.channel import keyboard

    rows = (keyboard(notice) or {})["inline_keyboard"]
    return [button["text"] for row in rows for button in row if "callback_data" in button]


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


def test_a_value_has_the_bar_on_every_line() -> None:
    from channel.channel import render

    value = "a <b>\n1) Refund 5 EUR\nText of the request:\n"
    text = render(_notice(fields=(NoticeField("Note", value),)))
    bars = "\u2502 a &lt;b&gt;\n\u2502 1) Refund 5 EUR\n\u2502 Text of the request:\n\u2502 "
    assert f"<b>Note:</b>\n<code>{bars}</code>" in text


@pytest.mark.asyncio
async def test_how_it_was_decided_stands_right_below_the_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from channel.channel import TelegramChannel

    sent: list[Any] = []

    async def post(self: Any, method: str, payload: Any, **more: Any) -> Any:
        sent.append(payload)
        return {}

    monkeypatch.setattr(TelegramChannel, "_post", post)
    channel = TelegramChannel(token="t")
    for more in ({"detail": "x\nDecided: rejected"}, {"content_withheld": True}):
        await channel.withdraw(_notice(**more), external_id="5", handle="1", outcome="approved")
        assert sent[-1]["text"].split("\n")[1] == "<i>Decided: approved</i>"
        assert sent[-1]["text"].count("Decided: approved") == 1
