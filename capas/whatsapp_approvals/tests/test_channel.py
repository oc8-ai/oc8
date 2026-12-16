"""The approvals number keeps to itself, and answers Meta's handshake.

A Meta app can route several numbers' deliveries to one callback, and the
customer number (`capas/whatsapp`) lives right next to this one. A signed
delivery for any other `phone_number_id` -- or one that names none -- must
never become a team member's decision, link code or chat message here.

Meta registers a callback only after a `GET` with `hub.mode=subscribe`, the
verify token typed into Meta and a `hub.challenge` to echo. The token is
compared in constant time with the `whatsapp/verify_token` secret core
resolved into this channel's config.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oc8.channels.notice import ChannelDecision, ChannelFreeText, ChannelLink

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
OWN = "106540352242922"
OTHER = "209999999999999"


def _evict() -> None:
    for stale in [n for n in sys.modules if n == "channel" or n.startswith("channel.")]:
        del sys.modules[stale]


@pytest.fixture(autouse=True)
def _plugin_path() -> Iterator[None]:
    _evict()
    sys.path.insert(0, str(PLUGIN_ROOT))
    yield
    sys.path.remove(str(PLUGIN_ROOT))
    _evict()


def _channel(**config: str) -> Any:
    from channel.channel import build

    return build({"bot_token": "t", "phone_number_id": OWN, **config})


def _delivery(*entries: tuple[str | None, dict[str, Any]]) -> dict[str, Any]:
    """One webhook with an entry per `(phone_number_id, message)`; None names
    no metadata at all."""
    out: list[dict[str, Any]] = []
    for number, message in entries:
        value: dict[str, Any] = {"messages": [{"from": "4915100", "id": "wamid.1", **message}]}
        if number is not None:
            value["metadata"] = {"display_phone_number": "15550783881", "phone_number_id": number}
        out.append({"changes": [{"value": value}]})
    return {"entry": out}


def _pressed(approval: uuid.UUID) -> dict[str, Any]:
    return {
        "interactive": {
            "type": "button_reply",
            "button_reply": {"id": f"{approval}:approve", "title": "Approve"},
        }
    }


def test_delivery_for_other_phone_number_id_is_dropped() -> None:
    channel = _channel()
    approval = uuid.uuid4()
    kinds: list[dict[str, Any]] = [
        _pressed(approval),
        {"text": {"body": "abc123"}},
        {"text": {"body": "hallo wie geht es"}},
        {"audio": {"id": "77", "mime_type": "audio/ogg"}},
    ]
    for message in kinds:
        assert channel.parse_inbound(_delivery((OTHER, message))) is None
        assert channel.parse_inbound(_delivery((None, message))) is None, "no metadata: dropped"
        assert channel.parse_inbound(_delivery((OWN, message))) is not None

    # A foreign entry first does not hide the own one behind it, nor does it
    # win over it.
    mixed = channel.parse_inbound(
        _delivery((OTHER, _pressed(uuid.uuid4())), (OWN, _pressed(approval)))
    )
    assert isinstance(mixed, ChannelDecision) and mixed.approval_id == approval
    chat = channel.parse_inbound(
        _delivery((OTHER, {"text": {"body": "fremd und lang"}}), (OWN, {"text": {"body": "x y"}}))
    )
    assert isinstance(chat, ChannelFreeText) and chat.text == "x y"


def test_the_module_functions_need_the_number_they_filter_by() -> None:
    from channel.channel import free_text_from, parse_reply

    link = _delivery((OWN, {"text": {"body": "abc123"}}))
    assert parse_reply(link, phone_number_id=OWN) == ChannelLink(
        code="abc123", external_id="4915100"
    )
    assert parse_reply(link, phone_number_id=OTHER) is None
    assert parse_reply(link, phone_number_id="") is None, "no number configured: nothing"
    chat = _delivery((OWN, {"text": {"body": "zwei worte"}}))
    assert free_text_from(chat, phone_number_id=OTHER) is None
    assert free_text_from(chat, phone_number_id=OWN) is not None


def _query(**over: str) -> dict[str, str]:
    return {
        "hub.mode": "subscribe",
        "hub.verify_token": "my-random-verify-token",
        "hub.challenge": "1158201444",
        **over,
    }


def test_handshake_constant_time_compare_and_mode_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import channel.channel as module

    compared: list[tuple[bytes, bytes]] = []
    real = module.hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        compared.append((a, b))
        return real(a, b)

    monkeypatch.setattr(module.hmac, "compare_digest", spy)
    channel = _channel(verify_token="my-random-verify-token")

    assert channel.handshake(_query()) == "1158201444"
    assert compared, "the token is compared with hmac.compare_digest"

    assert channel.handshake(_query(**{"hub.verify_token": "guess"})) is None
    assert channel.handshake(_query(**{"hub.mode": "unsubscribe"})) is None
    assert channel.handshake({k: v for k, v in _query().items() if k != "hub.mode"}) is None
    assert channel.handshake({k: v for k, v in _query().items() if k != "hub.challenge"}) is None


def test_no_verify_token_configured_answers_no_handshake() -> None:
    """An empty token typed into Meta must not match an unset one."""
    channel = _channel()
    assert channel.handshake(_query(**{"hub.verify_token": ""})) is None
    assert channel.handshake(_query()) is None
