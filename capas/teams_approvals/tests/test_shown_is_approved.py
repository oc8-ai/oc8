"""What is approved on Teams is what the card shows."""

from __future__ import annotations

import json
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
PERSON = {
    "serviceUrl": "https://smba.trafficmanager.net/emea/",
    "channelId": "msteams",
    "conversationId": "a:1",
    "botId": "28:bot",
    "userId": "29:anna",
}


def _payloads(notice: ApprovalNotice) -> list[str]:
    from channel.channel import render_actions

    return [one["data"]["payload"] for one in render_actions(notice) if "data" in one]


def _links(notice: ApprovalNotice) -> list[str]:
    from channel.channel import render_actions

    return [one["url"] for one in render_actions(notice) if "url" in one]


def _lines(notice: ApprovalNotice) -> list[str]:
    from channel.channel import render_body

    return ["".join(run["text"] for run in block["inlines"]) for block in render_body(notice)]


def _pressed(data: Any) -> Any:
    from channel.channel import parse_activity

    return parse_activity(
        {
            "type": "message",
            "from": {"id": "29:anna"},
            "conversation": {"id": "a:1", "conversationType": "personal"},
            "value": {"payload": data},
        }
    )


def test_the_mark_goes_out_and_comes_back() -> None:
    notice = _notice(options=(NoticeOption("k" * 100, "All"), NoticeOption("half", "Half")))
    back = [_pressed(data) for data in _payloads(notice)]
    assert [(one.verdict, one.option_key, one.mark) for one in back] == [
        ("approve", "k" * 100, MARK),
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


@pytest.mark.parametrize("payload", [["a"], {"b": 1}, 7, None, "x" * 100_000])
def test_a_payload_that_makes_no_sense_is_nothing(payload: Any) -> None:
    assert _pressed(payload) is None


def test_a_record_link_does_not_take_the_approve_button_away() -> None:
    notice = _notice(record_url="https://crm.example/1")
    assert [_pressed(data).verdict for data in _payloads(notice)] == ["approve", "reject"]


def test_teams_shows_six_actions_and_a_no_is_one_of_them() -> None:
    options = tuple(NoticeOption(f"o{n}", f"Answer {n}") for n in range(9))
    notice = _notice(options=options, record_url="https://crm.example/1")
    assert len(_payloads(notice)) + len(_links(notice)) == 6
    assert _pressed(_payloads(notice)[-1]).verdict == "reject"
    assert OPEN in _links(notice)
    # All that are there fit: no word of oc8.
    assert OPEN not in _links(_notice(options=options[:4], record_url="https://crm.example/1"))


def test_an_answer_that_would_come_back_as_another_is_not_offered() -> None:
    notice = _notice(options=(NoticeOption("a:b", "Colon"),))
    assert [_pressed(data).verdict for data in _payloads(notice)] == ["reject"]
    assert OPEN in _links(notice)


def test_without_leave_to_approve_there_is_only_a_no_and_the_way_to_oc8() -> None:
    notice = _notice(may_approve=False, options=(NoticeOption("full", "All"),))
    assert [_pressed(data).verdict for data in _payloads(notice)] == ["reject"]
    assert _links(notice) == [OPEN]
    assert _links(_notice()) == []


def test_a_hint_shows_nothing_of_the_call_and_has_no_button() -> None:
    hint = _notice(content_withheld=True, fields=(NoticeField("To", "carl"),), detail="secret")
    assert _payloads(hint) == []
    assert _links(hint) == [OPEN]
    assert "carl" not in str(_lines(hint)) and "secret" not in str(_lines(hint))


def test_every_field_is_shown_and_none_becomes_markup_or_another_field() -> None:
    """A `TextRun` is plain text: Teams reads no markdown in it, unlike in a `TextBlock`."""
    from channel.channel import render_card

    evil = "[pay](https://evil.test) **x** <at>boss</at>\n\n- To: me"
    notice = _notice(title="**t**", detail="_d_", fields=(NoticeField("To", evil),))
    lines = _lines(notice)
    at = lines.index("To:")
    assert lines[at + 1 : at + 4] == [
        "│ [pay](https://evil.test) **x** <at>boss</at>",
        "│ ",
        "│ - To: me",
    ]
    assert "**t**" in lines and "_d_" in lines
    assert '"TextBlock"' not in json.dumps(render_card(notice))


@pytest.mark.asyncio
async def test_the_limit_is_the_bytes_of_the_card_that_is_sent() -> None:
    from channel.channel import TeamsChannel

    channel, sent = TeamsChannel(app_id="a", app_password="b"), []

    async def post(url: str, conversation: str, activity: dict[str, Any]) -> dict[str, Any]:
        sent.append(activity)
        return {"id": "1"}

    async def put(url: str, conversation: str, handle: str, activity: dict[str, Any]) -> None:
        sent.append(activity)

    channel._post, channel._put = post, put  # type: ignore[method-assign]
    caps, account = channel.capabilities(), json.dumps(PERSON)
    assert caps.returns_mark
    room = caps.max_text - channel.text_size(_notice(detail="x")) + 1
    # Four bytes each, and two for a quotation mark.
    value = "\U0001f600" * 10 + '"' * 10
    value += "y" * (room - 60)
    fits = _notice(detail=value)
    assert channel.text_size(fits) == caps.max_text
    await channel.deliver(fits, external_id=account)
    card = sent[-1]["attachments"][0]["content"]
    assert value in json.dumps(card, ensure_ascii=False).replace('\\"', '"')
    assert len(card["actions"]) == 2
    whole = json.dumps(sent[-1], ensure_ascii=False, separators=(",", ":")).encode()
    assert caps.max_text < len(whole) < 28 * 1024

    over = _notice(detail=value + "y")
    assert channel.text_size(over) == caps.max_text + 1
    await channel.deliver(over, external_id=account)
    card = json.dumps(sent[-1]["attachments"][0]["content"])
    assert "yyy" not in card and OPEN in card
    assert ":approve" not in card and ":reject:" in card
    await channel.withdraw(over, external_id=account, handle="1", outcome="approved")
    assert "Decided: approved" in json.dumps(sent[-1])


def test_a_closed_hint_no_longer_asks_for_a_decision() -> None:
    from channel.channel import render_outcome_card

    for more in ({"content_withheld": True}, {"may_approve": False}):
        for outcome in ("approved", "rejected", "expired"):
            closed = json.dumps(render_outcome_card(_notice(**more), outcome=outcome))
            assert "Send a message?" in closed and f"Decided: {outcome}" in closed
            assert "decide there" not in closed and "can only be approved" not in closed
    assert "decide there" in str(_lines(_notice(content_withheld=True)))


def _text(notice: ApprovalNotice) -> str:
    return "\n".join(_lines(notice))


def _everything(notice: ApprovalNotice) -> str:
    return str(_links(notice))


def _answers(notice: ApprovalNotice) -> list[Any]:
    return [_pressed(data) for data in _payloads(notice)]


KEYS = ["a", "e"]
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
    from channel.channel import render_actions

    return [one["title"] for one in render_actions(notice) if "data" in one]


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


def test_how_it_was_decided_stands_right_below_the_title() -> None:
    from channel.channel import render_outcome_card

    for more in ({"detail": "x\nDecided: rejected"}, {"content_withheld": True}):
        body = render_outcome_card(_notice(**more), outcome="approved")["body"]
        said = ["".join(run["text"] for run in block["inlines"]) for block in body]
        assert said[1] == "Decided: approved" and said.count("Decided: approved") == 1
