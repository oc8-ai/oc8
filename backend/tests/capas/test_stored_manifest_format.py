"""What is stored about a capa stays readable by the release before.

`Manifest` refuses unknown keys, and oc8 stores a manifest as the model dumps
it: an attribute added to the model would otherwise be in every stored
manifest from then on, and after a rollback none of them could be read."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from oc8.capas.discovery import discover_plugins
from oc8.capas.manifest import parse_manifest
from oc8.capas.service import _artifact_hash

CAPAS = Path(__file__).resolve().parents[3] / "capas"

#: Attributes newer than 0.84.0: only a capa that uses one may store it.
NEWER = {
    "option_labels",
    "levels",
    "entries",
    "preselect",
    "names_account",
    "credential_launch_values",
    "data_areas",
    "metadata_tools",
    "unplaceable_tools",
    "data_fields",
    "path_arguments",
    "value_arguments",
    "field_list_arguments",
    "relation_fields",
    "to_many_fields",
    "field_areas",
    "filter_arguments",
    "sort_arguments",
    "refused_arguments",
    "plain_arguments",
    "world",
    "person_message",
    "conversation",
}

EXAMPLE: dict[str, Any] = {
    "name": "example",
    "version": "1.0.0",
    "type": "tool_pack",
    "tool_pack": {
        "connections": [
            {
                "name": "example",
                "server_url": "",
                "credential_type": "example_login",
                "credential_env_fields": {"EXAMPLE_TOKEN": "token"},
                "config": {"command": "python", "args": ["-m", "example"]},
            }
        ]
    },
    "credential_types": [
        {
            "name": "example_login",
            "display_name": "Example",
            "fields": [
                {"key": "mode", "label": "Mode", "kind": "select", "options": ["a", "b"]},
                {"key": "token", "label": "Token", "kind": "password"},
            ],
        }
    ],
    "setup": {"title": "Example", "fields": [{"key": "url", "label": "Address", "kind": "url"}]},
}
#: `_artifact_hash` of EXAMPLE, computed with the code of 0.84.0.
EXAMPLE_HASH_0_84 = "06a14a30b1c9b55458fa847c828b5fd28a92e8711fc18bd3ce8b3011b264bdde"


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(_keys(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_keys(v) for v in value))
    return set()


def test_a_manifest_is_stored_and_hashed_as_under_0_84() -> None:
    manifest = parse_manifest(EXAMPLE)
    assert not NEWER & _keys(manifest.model_dump(mode="json"))
    assert _artifact_hash(manifest).hex() == EXAMPLE_HASH_0_84


def test_only_the_capa_that_uses_a_newer_attribute_stores_it() -> None:
    using = set()
    for found in discover_plugins([str(CAPAS)]):
        assert found.valid and found.manifest is not None, found.error
        # `entries` is a word other tables may use: only these hold the new one.
        dumped = parse_manifest(found.manifest).model_dump(mode="json")
        fields = [f for t in dumped["credential_types"] for f in t["fields"]]
        fields += (dumped["setup"] or {}).get("fields", [])
        connections = (dumped["tool_pack"] or {}).get("connections", [])
        if NEWER & set().union(*map(set, fields), *map(set, connections)):
            using.add(found.name)
    # The messengers use `option_labels`, which every release since 0.85 reads.
    assert using == {"odoo_mcp", "telegram_approvals", "teams_approvals", "whatsapp_approvals"}


@pytest.mark.parametrize(
    "attribute",
    [
        {"option_labels": {"a": "First"}},
        {"preselect": "b"},
        {"names_account": False},
    ],
)
def test_an_attribute_in_use_is_stored(attribute: dict[str, Any]) -> None:
    data = json.loads(json.dumps(EXAMPLE))
    data["credential_types"][0]["fields"][0].update(attribute)
    dumped = parse_manifest(data).model_dump(mode="json")
    field = dumped["credential_types"][0]["fields"][0]
    assert attribute.items() <= field.items()
    assert NEWER & set(field) == set(attribute)
    assert parse_manifest(dumped) == parse_manifest(data)


def test_a_stored_manifest_without_world_reads_as_before() -> None:
    """The bytes a release before `world` stored: read, and given back as they
    were, so a rollback can read them too."""
    stored = parse_manifest(EXAMPLE).model_dump(mode="json")
    assert "world" not in stored["tool_pack"]["connections"][0]
    manifest = parse_manifest(stored)
    assert manifest.tool_pack is not None
    assert manifest.tool_pack.connections[0].world is None
    assert manifest.model_dump(mode="json") == stored
    assert _artifact_hash(manifest).hex() == EXAMPLE_HASH_0_84
