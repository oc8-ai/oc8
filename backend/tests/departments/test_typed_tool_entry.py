"""`typed_tool_entry`: a frame entry without the legacy `write`/`send` words.

With `grant_legacy` (a template being instantiated) the words grant `modify`
only where the entry does not say `modify` itself, the same way migration
0166 reads them: an explicit `modify` stays."""

from __future__ import annotations

from oc8.departments.frames import typed_tool_entry


def test_an_explicit_modify_false_stays_when_granting_legacy() -> None:
    raw = {"enabled": True, "read": True, "modify": False, "write": True, "send": True}
    assert typed_tool_entry(raw, grant_legacy=True) == {
        "enabled": True,
        "read": True,
        "modify": False,
    }


def test_an_absent_modify_is_granted_from_write_or_send() -> None:
    assert typed_tool_entry({"enabled": True, "send": True}, grant_legacy=True) == {
        "enabled": True,
        "modify": True,
    }


def test_an_absent_modify_with_both_words_false_is_off() -> None:
    assert typed_tool_entry({"enabled": True, "write": False}, grant_legacy=True) == {
        "enabled": True,
        "modify": False,
    }


def test_a_stored_frame_never_gains_modify() -> None:
    assert typed_tool_entry({"enabled": True, "write": True}, grant_legacy=False) == {
        "enabled": True,
        "modify": False,
    }
    assert typed_tool_entry(
        {"enabled": True, "write": True, "modify": True}, grant_legacy=False
    ) == {"enabled": True, "modify": True}
