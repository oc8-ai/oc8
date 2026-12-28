"""Value-safe catalogue of the events an automation may subscribe to.

Descriptors are deliberately display metadata only.  Secrets and connection
configuration stay behind their own services and never enter this module.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oc8.capas.manifest import TriggerConfigField


@dataclass(frozen=True, slots=True)
class AutomationEventConfigField:
    """A setting a trigger on the event takes (`capas.manifest.TriggerConfigField`)."""

    key: str
    label: str
    kind: str = "text"
    default: str = ""
    default_from: str = ""
    help: str = ""
    required: bool = False
    #: `(value, label)` of each static choice of a select or a list.
    options: tuple[tuple[str, str], ...] = ()
    #: The option source the editor asks for the choices (`oc8.triggers.options`).
    options_from: str = ""
    #: A list's size limit; 0 for every other kind.
    max_items: int = 0


@dataclass(frozen=True, slots=True)
class AutomationEventDescriptor:
    source: str
    type: str
    label: str
    description: str = ""
    #: The event comes from an outside system through a login: core polls
    #: for it (`oc8.events.sources`) or it is pushed to the capa's webhook
    #: (`oc8.events.webhooks`). The trigger editor offers it as its own tab.
    polled: bool = False
    #: Pushed to the capa's webhook rather than polled: nothing is "checked",
    #: a message arrives.
    pushed: bool = False
    #: The settings a trigger on this event takes, in the editor's order.
    config: tuple[AutomationEventConfigField, ...] = ()
    #: The trigger editor's name for its tab; `label` when empty.
    editor_label: str = ""
    #: The task text the editor suggests for a new trigger on it.
    task_default: str = ""
    #: Only a flow's trigger may listen on it (`collab.flow_finished`); an
    #: agent's trigger editor leaves it out.
    flow_only: bool = False


class DuplicateAutomationEvent(ValueError):
    """Raised when two catalogue entries claim the same source/type pair."""


_BUILTIN_EVENTS: tuple[AutomationEventDescriptor, ...] = (
    AutomationEventDescriptor(
        source="core",
        type="signal.received",
        label="Signal received",
        description="Run when a generic system signal is received.",
    ),
    # The finished-events (`oc8.collab.flow_finished`): a flow starts when
    # another run ends. Keys and choices are the ones the fire reads.
    AutomationEventDescriptor(
        source="core",
        type="agent_run.finished",
        label="Agent run finished",
        description="Start when a run of an agent ends, completed or failed.",
        flow_only=True,
        config=(
            AutomationEventConfigField(
                key="source_agent_id",
                label="Agent",
                kind="select",
                required=True,
                options_from="core.agents",
                help="Whose finished runs start the flow.",
            ),
            AutomationEventConfigField(
                key="outcome",
                label="Outcome",
                kind="select",
                default="any",
                options=(
                    ("any", "Completed or failed"),
                    ("completed", "Completed"),
                    ("failed", "Failed"),
                ),
            ),
        ),
    ),
    AutomationEventDescriptor(
        source="core",
        type="flow_run.finished",
        label="Flow finished",
        description="Start when a run of another flow ends.",
        flow_only=True,
        config=(
            AutomationEventConfigField(
                key="source_flow_id",
                label="Flow",
                kind="select",
                required=True,
                options_from="core.flows",
                help="Whose finished runs start this flow; never this flow itself.",
            ),
            AutomationEventConfigField(
                key="status",
                label="Status",
                kind="select",
                default="any",
                options=(
                    ("any", "Any ending"),
                    ("completed", "Completed"),
                    ("failed", "Failed"),
                    ("rejected", "Rejected"),
                ),
            ),
            AutomationEventConfigField(
                key="condition",
                label="Only if",
                help="A condition on the finished run's data, e.g. "
                "$.stages.review.result.score > 3",
            ),
        ),
    ),
    # Its settings are those of a watch (`world.watch.contract.WatchOn`), and it is made as
    # one: the ordinary trigger routes refuse it, so no editor is told of settings.
    AutomationEventDescriptor(
        source="core",
        type="world.changed",
        label="Something happened in the company overview",
        description="Start when something happens at an entry or in a list that is watched.",
    ),
)


#: The translations of the core events' texts, in a capa's i18n shape
#: (`{locale: {msgid: msgstr}}`, `capas.i18n.translations_for`).
CORE_I18N: dict[str, dict[str, str]] = {
    "de": {
        "Something happened in the company overview": ("In der Firmenübersicht ist etwas passiert"),
        "Start when something happens at an entry or in a list that is watched.": (
            "Starten, wenn an einem beobachteten Eintrag oder in einer beobachteten Liste "
            "etwas passiert."
        ),
        "Agent run finished": "Agentenlauf beendet",
        "Start when a run of an agent ends, completed or failed.": (
            "Starten, wenn ein Lauf eines Agenten endet, abgeschlossen oder fehlgeschlagen."
        ),
        "Agent": "Agent",
        "Whose finished runs start the flow.": "Wessen beendete Läufe den Flow starten.",
        "Outcome": "Ergebnis",
        "Completed or failed": "Abgeschlossen oder fehlgeschlagen",
        "Completed": "Abgeschlossen",
        "Failed": "Fehlgeschlagen",
        "Flow finished": "Flow beendet",
        "Start when a run of another flow ends.": (
            "Starten, wenn ein Lauf eines anderen Flows endet."
        ),
        "Flow": "Flow",
        "Whose finished runs start this flow; never this flow itself.": (
            "Wessen beendete Läufe diesen Flow starten; nie dieser Flow selbst."
        ),
        "Status": "Status",
        "Any ending": "Jedes Ende",
        "Rejected": "Abgelehnt",
        "Only if": "Nur wenn",
        "A condition on the finished run's data, e.g. $.stages.review.result.score > 3": (
            "Eine Bedingung auf die Daten des beendeten Laufs, z. B. "
            "$.stages.review.result.score > 3"
        ),
    }
}


def list_automation_events(
    *, plugin_descriptors: Iterable[AutomationEventDescriptor] = ()
) -> list[AutomationEventDescriptor]:
    """Return built-in neutral events plus descriptors from enabled plugins.

    An identifier is a stable ``(source, type)`` pair, so a collision is an
    error rather than an arbitrary load-order decision.
    """
    events = [*_BUILTIN_EVENTS, *plugin_descriptors]
    identifiers = [(event.source, event.type) for event in events]
    if len(identifiers) != len(set(identifiers)):
        raise DuplicateAutomationEvent("duplicate automation event source/type")
    return events


def _descriptor_from_manifest(plugin_name: str, value: Any) -> AutomationEventDescriptor | None:
    """Read only public event metadata from a plugin manifest entry."""
    if isinstance(value, str) and value:
        return AutomationEventDescriptor(source=plugin_name, type=value, label=value)
    if not isinstance(value, dict):
        return None
    event_type = value.get("type")
    if not isinstance(event_type, str) or not event_type:
        return None
    source = value.get("source", plugin_name)
    label = value.get("label", event_type)
    description = value.get("description", "")
    polled = value.get("polled", False)
    # A webhook event listens on a login like a polled one: the trigger
    # editor treats both alike (`TriggerDecl.webhook`).
    webhook = value.get("webhook", False)
    editor_label = value.get("editor_label", "")
    task_default = value.get("task_default", "")
    if not all(
        isinstance(item, str) for item in (source, label, description, editor_label, task_default)
    ):
        return None
    if not isinstance(polled, bool) or not isinstance(webhook, bool):
        return None
    raw_config = value.get("config", [])
    if not isinstance(raw_config, list):
        return None
    try:
        config = tuple(TriggerConfigField.model_validate(item) for item in raw_config)
    except ValidationError:
        return None
    return AutomationEventDescriptor(
        source=source,
        type=event_type,
        label=label or event_type,
        description=description,
        polled=polled or webhook,
        pushed=webhook,
        config=tuple(
            AutomationEventConfigField(
                key=field.key,
                label=field.label,
                kind=field.kind,
                default=field.default,
                default_from=field.default_from,
                help=field.help,
                required=field.required,
                options=tuple((option.value, option.label) for option in field.options),
                options_from=field.options_from,
                max_items=field.max_items or 0,
            )
            for field in config
        ),
        editor_label=editor_label,
        task_default=task_default,
    )


async def installed_plugin_event_descriptors(db: AsyncSession) -> list[AutomationEventDescriptor]:
    """Read descriptor metadata from this tenant's enabled plugin versions."""
    from oc8.models import Capa, CapaInstallation, CapaVersion

    rows = (
        await db.execute(
            select(Capa.name, CapaVersion.manifest)
            .join(CapaInstallation, CapaInstallation.capa_id == Capa.id)
            .join(CapaVersion, CapaInstallation.version_id == CapaVersion.id)
            .where(CapaInstallation.status == "enabled")
        )
    ).all()
    descriptors: list[AutomationEventDescriptor] = []
    for plugin_name, manifest in rows:
        triggers = (manifest or {}).get("triggers", [])
        if not isinstance(triggers, list):
            continue
        descriptors.extend(
            descriptor
            for value in triggers
            if (descriptor := _descriptor_from_manifest(plugin_name, value)) is not None
        )
    return descriptors


async def list_installed_automation_events(db: AsyncSession) -> list[AutomationEventDescriptor]:
    return list_automation_events(plugin_descriptors=await installed_plugin_event_descriptors(db))
