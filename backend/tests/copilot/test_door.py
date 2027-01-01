import pytest

from oc8.copilot.door import chat_door, door_of


def test_door_of() -> None:
    assert door_of({"door": "followup", "chat_channel": "zz_unknown"}) == "followup"
    assert door_of({"chat_channel": "zz_unknown", "chat_channel_external_id": "1"}) == "messenger"
    assert door_of({"door": "web"}) == "web"
    assert door_of(None) == "web"


def test_door_of_stamped_and_fallbacks() -> None:
    assert door_of({"door": "messenger"}) == "messenger"
    assert door_of({"followup": {"responsibility_id": "x"}}) == "followup"
    assert door_of({"door": "bogus", "chat_channel": "zz_unknown"}) == "messenger"
    assert door_of({}) == "web"


def test_an_old_stamp_is_read_as_the_messenger_door() -> None:
    """A run from before the door had its own name still wakes, delegates and is read."""
    old = {"door": "telegram", "chat_session_id": "x"}
    assert door_of(old) == "messenger"
    assert chat_door("chat", old) == "messenger"
    assert chat_door("delegation", old) is None


@pytest.mark.parametrize("stamp", ["carrier-pigeon", "zz_unknown", None, 7, ["web"]])
def test_unrecognised_stamped_door_is_the_most_restrictive(stamp: object) -> None:
    assert door_of({"door": stamp}) == "messenger"
    assert chat_door("chat", {"door": stamp}) is None
