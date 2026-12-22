"""Every shipped event that hands an agent words a person wrote says so
(`TriggerDecl.person_message`): its runs answer to somebody outside, not to
nobody. An event missing here fails, so a new one is decided on, not forgotten."""

from __future__ import annotations

import re
from pathlib import Path

from oc8.capas.discovery import discover_plugins
from oc8.capas.manifest import TriggerDecl, parse_manifest

_CAPAS = Path(__file__).resolve().parents[3] / "capas"

#: (capa, event) -> whether it delivers a message a person wrote.
SHIPPED = {
    ("discord", "discord.message_received"): True,
    ("email", "mail.received"): True,
    ("google_workspace", "mail.received"): True,
    ("microsoft365", "mail.received"): True,
    ("slack", "slack.message_received"): True,
    ("teams", "teams.message_received"): True,
    ("whatsapp", "whatsapp.message_received"): True,
}
_LOOKS_LIKE_ONE = re.compile(r"mail|message|chat|comment|reply|post\b", re.IGNORECASE)


def _events() -> dict[tuple[str, str], TriggerDecl]:
    return {
        (plugin.plugin_id, decl.type): decl
        for plugin in discover_plugins([str(_CAPAS)])
        if plugin.manifest is not None
        for decl in parse_manifest(plugin.manifest).triggers
        if isinstance(decl, TriggerDecl)
    }


def test_every_shipped_event_is_listed_with_what_it_declares() -> None:
    assert {key: decl.person_message for key, decl in _events().items()} == SHIPPED


def test_an_event_that_reads_like_a_message_declares_it() -> None:
    for key, decl in _events().items():
        words = f"{decl.type} {decl.label} {decl.description}"
        assert decl.person_message or not _LOOKS_LIKE_ONE.search(words), key


def test_an_event_declares_no_message_by_default() -> None:
    assert TriggerDecl(type="x").person_message is False
