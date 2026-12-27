"""`TelegramChannel.parse_inbound` -- the free-text branch (Task 7 of the
oc8 Assistant/Telegram plan). Confirms an ordinary message resolves to a
`ChannelFreeText`, while a `/start <code>` link attempt and a callback
button tap still resolve to their existing variants, not this new one."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from oc8.channels.notice import ChannelDecision, ChannelFreeText, ChannelLink

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _evict() -> None:
    """Drop any cached `channel` module before/after each test -- `channel/`
    is a shared folder name across plugins (this one AND whatsapp_approvals
    both ship one), and sys.modules is keyed by NAME, not path. Mirrors
    google_workspace/tests/test_connector.py's convention for the same
    generic-name collision."""
    for _stale in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
        del sys.modules[_stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    """Make THIS plugin's `channel` package the one that resolves, for each
    test. The real runtime reaches it through `oc8.capas.loader`, which
    inserts the plugin folder into `sys.path` itself; a test that never
    calls the loader needs the same insertion done by hand."""
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


def _channel():
    from channel.channel import TelegramChannel

    return TelegramChannel(token="t", max_classification="public", webhook_secret="s")


def test_a_bare_text_message_parses_as_free_text() -> None:
    update = {"message": {"text": "Bitte alle Tickets abarbeiten", "from": {"id": 42}}}
    parsed = _channel().parse_inbound(update)
    assert isinstance(parsed, ChannelFreeText)
    assert parsed.text == "Bitte alle Tickets abarbeiten"
    assert parsed.external_id == "42"


def test_a_start_command_with_a_bare_code_is_still_a_link_not_free_text() -> None:
    update = {"message": {"text": "/start abc123XYZ", "from": {"id": 42}}}
    parsed = _channel().parse_inbound(update)
    assert isinstance(parsed, ChannelLink)


def test_a_callback_button_tap_is_still_a_decision_not_free_text() -> None:
    update = {
        "callback_query": {
            "id": "cb1",
            "data": "00000000-0000-0000-0000-000000000001:approve",
            "from": {"id": 42},
        }
    }
    parsed = _channel().parse_inbound(update)
    assert isinstance(parsed, ChannelDecision)


def test_an_empty_message_parses_to_nothing() -> None:
    update = {"message": {"text": "", "from": {"id": 42}}}
    assert _channel().parse_inbound(update) is None


def test_a_message_with_no_sender_parses_to_nothing() -> None:
    update = {"message": {"text": "hello"}}
    assert _channel().parse_inbound(update) is None


NORA = {"id": 42, "is_bot": False}
ALONE = {"id": 42, "type": "private"}
#: What Telegram sends in the name of an admin who stays anonymous: one account for all.
ANONYMOUS = {"id": 1087968824, "is_bot": True}
PRESSED = "00000000-0000-0000-0000-000000000001:approve"


def _said(chat: dict[str, object] | None, **more: object) -> list[dict[str, object]]:
    """A code, a sentence, a voice message and a button, each from `chat`."""
    there: dict[str, object] = {"message_id": 1, "from": NORA, **more}
    if chat is not None:
        there["chat"] = chat
    voice = {"file_id": "f", "duration": 1}
    return [
        {"message": {**there, "text": "/start abc123XYZ"}},
        {"message": {**there, "text": "What is new?"}},
        {"message": {**there, "voice": voice}},
        {"callback_query": {"id": "cb", "data": PRESSED, "from": NORA, "message": there}},
    ]


def test_only_a_private_chat_is_direct() -> None:
    for update in _said(ALONE):
        parsed = _channel().parse_inbound(update)
        assert parsed is not None and parsed.direct and parsed.external_id == "42"


@pytest.mark.parametrize(
    ("chat", "more"),
    [
        ({"id": -5, "type": "group"}, {}),
        ({"id": -1005, "type": "supergroup"}, {}),
        ({"id": -1005, "type": "supergroup"}, {"from": ANONYMOUS}),
        ({"id": -1006, "type": "channel"}, {}),
        ({"id": 42}, {}),
        (None, {}),
        # The bot reads along in somebody's own chats with others.
        (ALONE, {"business_connection_id": "b1"}),
    ],
)
def test_no_other_chat_is(chat: dict[str, object] | None, more: dict[str, object]) -> None:
    for update in _said(chat, **more):
        parsed = _channel().parse_inbound(update)
        assert parsed is not None and not parsed.direct


def test_a_button_without_its_message_is_not_direct() -> None:
    parsed = _channel().parse_inbound(
        {"callback_query": {"id": "cb", "data": PRESSED, "from": NORA, "inline_message_id": "i"}}
    )
    assert parsed is not None and not parsed.direct


@pytest.mark.parametrize("kind", ["channel_post", "edited_message", "business_message"])
def test_other_updates_are_not_read(kind: str) -> None:
    for update in _said(ALONE)[:3]:
        assert _channel().parse_inbound({kind: update["message"]}) is None


@pytest.mark.parametrize("mark", ["forward_origin", "forward_date"])
def test_a_forwarded_code_links_nobody(mark: str) -> None:
    """Else whoever passes on another's message has linked their own account to them."""
    code, *_ = _said(ALONE, **{mark: {"type": "user"}})
    parsed = _channel().parse_inbound(code)
    assert isinstance(parsed, ChannelFreeText)


@pytest.mark.asyncio
async def test_nothing_goes_to_a_group(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from oc8.channels.notice import ApprovalNotice

    channel, sent = _channel(), []

    async def post(method: str, payload: dict[str, object]) -> dict[str, object]:
        sent.append((method, payload))
        return {"message_id": 1}

    monkeypatch.setattr(channel, "_post", post)
    notice = ApprovalNotice(uuid.uuid4(), uuid.uuid4(), "Pay?", "")
    for account in ("-5", "-1005", "@news", "", "0"):
        assert not channel.is_direct(account)
        assert await channel.deliver(notice, external_id=account) is None
        await channel.withdraw(notice, external_id=account, handle="1", outcome="approved")
        await channel.say(account, "Your mail from Carl")
    assert sent == []
    await channel.say("42", "Your mail from Carl")
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_a_group_hears_where_to_write_only_if_it_began(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel, sent = _channel(), []

    async def post(_method: str, payload: dict[str, object]) -> dict[str, object]:
        sent.append(payload)
        return {}

    monkeypatch.setattr(channel, "_post", post)
    began, *others, pressed = _said({"id": -5, "type": "group"})
    assert [channel.asked_in(update) for update in others] == [None, None]
    assert channel.asked_in(began) == "-5"
    # Each press, as only who pressed is told.
    assert channel.asked_in(pressed) == "cb"
    assert channel.asked_in(_said(ALONE, business_connection_id="b1")[0]) is None
    await channel.point_to_direct_chat(pressed)
    [said] = sent
    assert said["callback_query_id"] == "cb" and "direct chat" in str(said["text"])
    sent.clear()
    await channel.point_to_direct_chat(began)
    [said] = sent
    assert said["chat_id"] == -5 and "direct chat" in str(said["text"])
    assert "abc123XYZ" not in str(said) and "42" not in str(said)
