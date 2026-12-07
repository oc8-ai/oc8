from __future__ import annotations

from dataclasses import fields

import pytest

from oc8.automation.catalogue import (
    AutomationEventConfigField,
    AutomationEventDescriptor,
    DuplicateAutomationEvent,
    list_automation_events,
)


def test_event_descriptors_are_value_safe_metadata_only() -> None:
    """The automation catalogue is suitable for UI/model context, never secrets."""
    assert [field.name for field in fields(AutomationEventDescriptor)] == [
        "source",
        "type",
        "label",
        "description",
        "polled",
        "pushed",
        "config",
        "editor_label",
        "task_default",
    ]
    # A setting declares how it is shown, filled and chosen from, never a
    # value: its choices are the capa's static ones or the NAME of an option
    # source, which is asked through the agent's login only when a person
    # edits a trigger (`oc8.triggers.options`).
    assert [field.name for field in fields(AutomationEventConfigField)] == [
        "key",
        "label",
        "kind",
        "default",
        "default_from",
        "help",
        "required",
        "options",
        "options_from",
        "max_items",
    ]


def test_catalogue_combines_neutral_and_plugin_events() -> None:
    plugin_event = AutomationEventDescriptor(
        source="plugin.example", type="record.updated", label="Record updated"
    )

    events = list_automation_events(plugin_descriptors=[plugin_event])

    assert plugin_event in events
    assert any(event.source == "core" for event in events)


def test_catalogue_rejects_duplicate_source_and_type() -> None:
    event = AutomationEventDescriptor(source="plugin.example", type="record.updated", label="x")

    with pytest.raises(DuplicateAutomationEvent):
        list_automation_events(plugin_descriptors=[event, event])


def test_a_webhook_event_is_polled_for_the_editor_and_marked_pushed() -> None:
    from oc8.automation.catalogue import _descriptor_from_manifest

    pushed = _descriptor_from_manifest(
        "teams", {"type": "teams.message_received", "label": "New message", "webhook": True}
    )
    polled = _descriptor_from_manifest(
        "mail", {"type": "mail.received", "label": "New mail", "polled": True}
    )
    assert pushed is not None and polled is not None
    assert (pushed.polled, pushed.pushed) == (True, True)
    assert (polled.polled, polled.pushed) == (True, False)
