"""The kinds of setting a capa's trigger declares: text, boolean, select and
list, each with help text, and options that are static or come from the
connection. A manifest written before kinds existed still parses."""

from __future__ import annotations

from typing import Any

import pytest

from oc8.automation.catalogue import _descriptor_from_manifest
from oc8.capas.manifest import (
    ManifestError,
    TriggerConfigField,
    TriggerConfigOption,
    TriggerDecl,
    parse_manifest,
)


def _with_config(*fields: dict[str, Any], **decl: Any) -> dict[str, Any]:
    return {
        "name": "p",
        "version": "1.0.0",
        "triggers": [
            {
                "type": "item.arrived",
                "label": "New item",
                "polled": True,
                "config": list(fields),
                **decl,
            }
        ],
    }


def _fields(*fields: dict[str, Any]) -> list[TriggerConfigField]:
    decl = parse_manifest(_with_config(*fields)).triggers[0]
    assert isinstance(decl, TriggerDecl)
    return decl.config


def test_a_setting_without_a_kind_is_text_as_before() -> None:
    (field,) = _fields({"key": "folder", "label": "Folder", "default": "INBOX"})

    assert field == TriggerConfigField(key="folder", label="Folder", default="INBOX")
    assert (field.kind, field.help, field.required, field.options, field.options_from) == (
        "text",
        "",
        False,
        [],
        "",
    )


def test_every_kind_parses_with_help_and_required() -> None:
    text, switch, choice, many = _fields(
        {"key": "filter", "label": "Contains", "help": "Only items with this text."},
        {"key": "mentions", "label": "Only mentions", "kind": "boolean", "default": "true"},
        {
            "key": "mode",
            "label": "Mode",
            "kind": "select",
            "required": True,
            "default": "all",
            "options": [{"value": "all", "label": "Everything"}, {"value": "new"}],
        },
        {"key": "channels", "label": "Channels", "kind": "list", "max_items": 5},
    )

    assert text.help == "Only items with this text."
    assert (switch.kind, switch.default) == ("boolean", "true")
    assert choice.required is True
    assert choice.options == [
        TriggerConfigOption(value="all", label="Everything"),
        TriggerConfigOption(value="new", label=""),
    ]
    assert (many.kind, many.max_items) == ("list", 5)


def test_options_may_come_from_the_connection() -> None:
    choice, many = _fields(
        {"key": "folder", "label": "Folder", "kind": "select", "options_from": "folders"},
        {"key": "channels", "label": "Channels", "kind": "list", "options_from": "channels"},
    )

    assert (choice.options_from, choice.options) == ("folders", [])
    assert many.options_from == "channels"


@pytest.mark.parametrize(
    "field",
    [
        # An unknown kind.
        {"key": "a", "label": "A", "kind": "number"},
        # A switch is on or off.
        {"key": "a", "label": "A", "kind": "boolean", "default": "maybe"},
        # A select needs something to choose from.
        {"key": "a", "label": "A", "kind": "select"},
        # Its default is one of its options.
        {"key": "a", "label": "A", "kind": "select", "default": "z", "options": [{"value": "x"}]},
        # Options are a select's or a list's.
        {"key": "a", "label": "A", "options": [{"value": "x"}]},
        {"key": "a", "label": "A", "kind": "boolean", "options_from": "things"},
        # The same option twice.
        {"key": "a", "label": "A", "kind": "select", "options": [{"value": "x"}, {"value": "x"}]},
        # An option with no value.
        {"key": "a", "label": "A", "kind": "select", "options": [{"value": ""}]},
        # A list is bounded.
        {"key": "a", "label": "A", "kind": "list", "max_items": 0},
        {"key": "a", "label": "A", "kind": "list", "max_items": 51},
        {"key": "a", "label": "A", "max_items": 3},
        # A list's default is short values, each one of its options.
        {"key": "a", "label": "A", "kind": "list", "default": "x," + "y" * 101},
        {"key": "a", "label": "A", "kind": "list", "default": "z", "options": [{"value": "x"}]},
        # What reads the connection's setup stays a text setting.
        {"key": "a", "label": "A", "kind": "boolean", "default_from": "b"},
        {"key": "a", "label": "A", "kind": "list", "allowed_from": "b"},
        # A name, not a path.
        {"key": "a", "label": "A", "kind": "select", "options_from": "a.b:c"},
        {"key": "a", "label": "A", "help": "x" * 501},
    ],
)
def test_a_setting_that_does_not_fit_its_kind_is_refused(field: dict[str, Any]) -> None:
    with pytest.raises(ManifestError):
        parse_manifest(_with_config(field))


def test_too_many_options_are_refused() -> None:
    options = [{"value": f"v{i}"} for i in range(101)]

    with pytest.raises(ManifestError):
        parse_manifest(
            _with_config({"key": "a", "label": "A", "kind": "select", "options": options})
        )


def test_an_event_may_suggest_its_task() -> None:
    decl = parse_manifest(_with_config(task_default="Read the new item.")).triggers[0]

    assert isinstance(decl, TriggerDecl)
    assert decl.task_default == "Read the new item."
    assert TriggerDecl(type="x").task_default == ""


def test_the_catalogue_exposes_every_part_of_a_setting() -> None:
    manifest = parse_manifest(
        _with_config(
            {
                "key": "mode",
                "label": "Mode",
                "kind": "select",
                "help": "What starts the agent.",
                "required": True,
                "default": "all",
                "options": [{"value": "all", "label": "Everything"}],
            },
            {"key": "channels", "label": "Channels", "kind": "list", "options_from": "channels"},
            task_default="Read the new item.",
        )
    )

    event = _descriptor_from_manifest("p", manifest.model_dump()["triggers"][0])

    assert event is not None
    assert event.task_default == "Read the new item."
    mode, channels = event.config
    assert (mode.kind, mode.help, mode.required, mode.default) == (
        "select",
        "What starts the agent.",
        True,
        "all",
    )
    assert mode.options == (("all", "Everything"),)
    assert (channels.kind, channels.options_from, channels.max_items) == ("list", "channels", 20)
