"""A trigger's settings checked against what its event declares: on save,
and again on what is stored before every poll."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.capas.manifest import TriggerConfigField
from oc8.triggers.settings import (
    SettingRefused,
    clean_value,
    default_value,
    stored_config,
)


def _field(**spec: Any) -> TriggerConfigField:
    return TriggerConfigField.model_validate({"key": "s", "label": "S", **spec})


def test_defaults_follow_the_kind() -> None:
    assert default_value(_field(default="INBOX")) == "INBOX"
    assert default_value(_field(kind="boolean")) is False
    assert default_value(_field(kind="boolean", default="true")) is True
    assert default_value(_field(kind="list")) == []
    assert default_value(_field(kind="list", default="a, b")) == ["a", "b"]
    assert default_value(_field(kind="select", options=[{"value": "x"}], default="x")) == "x"


def test_text_is_trimmed_and_bounded() -> None:
    assert clean_value(_field(), "  hello ") == "hello"
    assert clean_value(_field(default="d"), None) == "d"
    # A blank text takes its default, as before kinds existed.
    assert clean_value(_field(default="d"), "   ") == "d"
    with pytest.raises(SettingRefused, match="must be text"):
        clean_value(_field(), 5)
    with pytest.raises(SettingRefused, match="longer than 200"):
        clean_value(_field(), "x" * 201)


@pytest.mark.parametrize(
    ("given", "expected"),
    [(True, True), (False, False), ("true", True), ("false", False), ("Yes", True), ("0", False)],
)
def test_a_switch_takes_a_boolean_or_its_spelling(given: Any, expected: bool) -> None:
    assert clean_value(_field(kind="boolean"), given) is expected


def test_a_switch_refuses_anything_else() -> None:
    assert clean_value(_field(kind="boolean", default="true"), None) is True
    assert clean_value(_field(kind="boolean", default="true"), "") is True
    with pytest.raises(SettingRefused, match="on or off"):
        clean_value(_field(kind="boolean"), "maybe")
    with pytest.raises(SettingRefused, match="on or off"):
        clean_value(_field(kind="boolean"), 1)


def test_a_select_takes_one_of_its_options() -> None:
    field = _field(kind="select", options=[{"value": "all"}, {"value": "new"}], default="all")

    assert clean_value(field, "new") == "new"
    assert clean_value(field, None) == "all"
    with pytest.raises(SettingRefused, match="one of: all, new"):
        clean_value(field, "old")


def test_a_select_fed_by_the_connection_takes_any_short_text() -> None:
    field = _field(kind="select", options_from="folders")

    assert clean_value(field, " Archive/2026 ") == "Archive/2026"
    with pytest.raises(SettingRefused, match="longer than 200"):
        clean_value(field, "x" * 201)


def test_a_list_takes_values_or_a_separated_string() -> None:
    field = _field(kind="list", max_items=3)

    assert clean_value(field, ["a", " b ", "a", ""]) == ["a", "b"]
    assert clean_value(field, "a, b\nc") == ["a", "b", "c"]
    assert clean_value(field, None) == []
    with pytest.raises(SettingRefused, match="at most 3"):
        clean_value(field, ["a", "b", "c", "d"])
    with pytest.raises(SettingRefused, match="longer than 100"):
        clean_value(field, ["x" * 101])
    with pytest.raises(SettingRefused, match="list of short texts"):
        clean_value(field, [1, 2])
    with pytest.raises(SettingRefused, match="list of short texts"):
        clean_value(field, {"a": 1})


def test_a_list_with_static_options_takes_only_those() -> None:
    field = _field(kind="list", options=[{"value": "a"}, {"value": "b"}])

    assert clean_value(field, ["b"]) == ["b"]
    with pytest.raises(SettingRefused, match="one of: a, b"):
        clean_value(field, ["c"])


def test_a_required_setting_must_have_a_value() -> None:
    with pytest.raises(SettingRefused, match="is required"):
        clean_value(_field(required=True), "")
    with pytest.raises(SettingRefused, match="is required"):
        clean_value(_field(kind="list", required=True), [])
    assert clean_value(_field(required=True, default="d"), None) == "d"
    # Emptied on purpose, a required list is still refused.
    with pytest.raises(SettingRefused, match="is required"):
        clean_value(_field(kind="list", required=True, default="a"), [])


def test_an_explicit_empty_value_clears_a_list_or_select_that_has_a_default() -> None:
    # Left out, the default; emptied on purpose, empty -- or a person could
    # never remove a default list or choice.
    assert clean_value(_field(kind="list", default="a, b"), None) == ["a", "b"]
    assert clean_value(_field(kind="list", default="a, b"), []) == []
    assert clean_value(_field(kind="list", default="a, b"), "") == []
    choice = _field(kind="select", options=[{"value": "all"}], default="all")
    assert clean_value(choice, "") == ""
    # A switch has no empty: it is on or off.
    assert clean_value(_field(kind="boolean", default="true"), "") is True


def test_stored_settings_get_defaults_for_what_a_newer_capa_added() -> None:
    fields = [
        _field(key="folder", default="INBOX"),
        _field(key="mentions", kind="boolean", default="true"),
        _field(key="channels", kind="list"),
    ]

    config, refused = stored_config(fields, {"folder": "Archive"})

    assert refused is None
    assert config == {"folder": "Archive", "mentions": True, "channels": []}


def test_stored_settings_drop_what_the_capa_no_longer_declares() -> None:
    config, refused = stored_config([_field(key="folder")], {"folder": "a", "gone": "b"})

    assert (config, refused) == ({"folder": "a"}, None)


def test_a_stored_value_that_no_longer_fits_is_refused() -> None:
    fields = [_field(key="mode", kind="select", options=[{"value": "all"}], default="all")]

    config, refused = stored_config(fields, {"mode": "old"})

    assert refused is not None and "'mode'" in refused
    assert config == {}
