"""A trigger's settings, checked against what its event declares
(`capas.manifest.TriggerConfigField`).

`Trigger.event_config` holds one JSON value per declared setting: a string
(`text`, `select`), a boolean (`boolean`) or a list of strings (`list`).
`clean_value` turns what a person, a template or the Copilot handed over into
that value or says why not (`SettingRefused`): left out, a setting takes its
default; a list or select emptied on purpose stays empty. It also takes each
kind written as a string ("true", "a, b"), which is all a template or the Copilot can send.
`stored_config` does the same for what is stored, before every poll: a
setting a newer version of the capa added gets its default, one it dropped is
left out, and a value that no longer fits is named instead of polled.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from oc8.capas.manifest import (
    TRIGGER_CONFIG_VALUE_MAX,
    TRIGGER_LIST_DEFAULT_ITEMS,
    TRIGGER_LIST_ITEM_MAX,
    TriggerConfigField,
    split_list_setting,
)

SettingValue = str | bool | list[str]

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off"})


class SettingRefused(ValueError):
    """A value its setting does not take. The text is ours and safe to show."""


class SettingMissing(SettingRefused):
    """A required setting without a value: nothing is wrong with what was
    given, something is still to be filled in."""


def default_value(field: TriggerConfigField) -> SettingValue:
    if field.kind == "boolean":
        return field.default == "true"
    if field.kind == "list":
        return split_list_setting(field.default)
    return field.default


def _one_of(field: TriggerConfigField, values: Iterable[str]) -> None:
    allowed = [option.value for option in field.options]
    if not allowed:
        return
    for value in values:
        if value not in allowed:
            raise SettingRefused(f"the setting {field.key!r} must be one of: {', '.join(allowed)}")


def _text(field: TriggerConfigField, given: Any) -> str:
    if given is None:
        return ""
    if not isinstance(given, str):
        raise SettingRefused(f"the setting {field.key!r} must be text")
    value = given.strip()
    if len(value) > TRIGGER_CONFIG_VALUE_MAX:
        raise SettingRefused(
            f"the setting {field.key!r} is longer than {TRIGGER_CONFIG_VALUE_MAX} characters"
        )
    return value


def _boolean(field: TriggerConfigField, given: Any) -> bool | None:
    if isinstance(given, bool):
        return given
    if given is None or (isinstance(given, str) and not given.strip()):
        return None
    if isinstance(given, str):
        word = given.strip().lower()
        if word in _TRUE:
            return True
        if word in _FALSE:
            return False
    raise SettingRefused(f"the setting {field.key!r} must be on or off")


def _list(field: TriggerConfigField, given: Any) -> list[str]:
    if given is None:
        return []
    if isinstance(given, str):
        items = split_list_setting(given)
    elif isinstance(given, list) and all(isinstance(item, str) for item in given):
        items = list(dict.fromkeys(item.strip() for item in given if item.strip()))
    else:
        raise SettingRefused(f"the setting {field.key!r} must be a list of short texts")
    limit = field.max_items or TRIGGER_LIST_DEFAULT_ITEMS
    if len(items) > limit:
        raise SettingRefused(f"the setting {field.key!r} takes at most {limit} values")
    if any(len(item) > TRIGGER_LIST_ITEM_MAX for item in items):
        raise SettingRefused(
            f"a value of the setting {field.key!r} is longer than "
            f"{TRIGGER_LIST_ITEM_MAX} characters"
        )
    return items


def clean_value(field: TriggerConfigField, given: Any) -> SettingValue:
    """`given` as the value `field` stores. A value that is left out (None)
    becomes the default. A list or a select that is emptied on purpose
    (`[]`, `""`) stays empty, so its default can be removed. A blank text
    still becomes its default, as it always has: the pollers written for
    text settings (a mail folder) were never handed an empty one. A switch
    has no empty. A required setting refuses an empty value. Raises
    `SettingRefused`."""
    value: SettingValue
    if field.kind == "boolean":
        switch = _boolean(field, given)
        return default_value(field) if switch is None else switch
    if given is None:
        value = default_value(field)
    elif field.kind == "list":
        value = _list(field, given)
    else:
        value = _text(field, given)
        if field.kind == "text" and not value:
            value = field.default
    if field.kind == "list":
        assert isinstance(value, list)
        _one_of(field, value)
    elif value:
        assert isinstance(value, str)
        _one_of(field, [value])
    if field.required and not value:
        raise SettingMissing(f"the setting {field.key!r} is required")
    return value


def stored_config(
    fields: Iterable[TriggerConfigField], stored: dict[str, Any] | None
) -> tuple[dict[str, SettingValue], str | None]:
    """What is stored, as the declaration reads it now, and why it is refused
    (None: it is not; then the config is complete). A required text setting
    that reads the connection's setup (`default_from`) is not refused for
    being empty here: the save filled it, and a poller sees what was saved."""
    stored = stored or {}
    out: dict[str, SettingValue] = {}
    for field in fields:
        try:
            out[field.key] = clean_value(field, stored.get(field.key))
        except SettingRefused as exc:
            if field.default_from and field.key not in stored:
                out[field.key] = ""
                continue
            return {}, str(exc)
    return out, None
