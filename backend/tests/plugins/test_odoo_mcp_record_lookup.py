"""odoo_mcp's `record_lookup` seam, read from the REAL tool_pack.toml: how a
record rule reads the record an Odoo call acts on (`guardrails.record_source`).

The response shapes under `capas/odoo_mcp/tests/fixtures/record_lookup/` are
derived from the mcp-server-odoo 0.9.0 source, not recorded live:
`get_record` returns `RecordResult` (`{"record": {...}, "metadata", ...}`;
Odoo's `read` always carries `id`), `search_records` returns `SearchResult`
(`{"records": [...], "total", ...}`), and the `odoo://{model}/fields`
resource is formatted text (`_format_fields_result`), not JSON -- so the seam
declares no `schema_resource` and the picker falls back to the sample's keys.
Live verification is an E2E follow-up.
"""

from __future__ import annotations

import json
from pathlib import Path

from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.guardrails.facts import dig
from oc8.guardrails.lookup import read_request, read_value
from oc8.guardrails.record_source import lookup_spec, proposed_check_path

_PLUGINS_DIR = Path(__file__).resolve().parents[3] / "capas"
_FIXTURES = _PLUGINS_DIR / "odoo_mcp" / "tests" / "fixtures" / "record_lookup"

#: update_record's arguments (mcp-server-odoo 0.9.0).
_UPDATE_SCHEMA = {
    "type": "object",
    "properties": {"model": {}, "record_id": {}, "values": {}, "context": {}},
}


def _manifest() -> tuple[str, ToolPackConnection]:
    found = find_plugin("odoo_mcp", [str(_PLUGINS_DIR)])
    assert found is not None and found.valid, found and found.error
    assert found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    return manifest.version, manifest.tool_pack.connections[0]


def manifest_version(name: str) -> str:
    assert name == "odoo_mcp"
    return _manifest()[0]


def test_odoo_manifest_declares_a_read_only_lookup() -> None:
    conn = _manifest()[1]
    spec = lookup_spec(conn.config)
    assert spec is not None
    assert isinstance(conn.scopes, dict)
    assert spec.read_tool in conn.scopes["read"]
    assert spec.example_tool in conn.scopes["read"]
    for listed in ("outward_tools", "destructive_tools", "irreversible_tools"):
        assert spec.read_tool not in (conn.config.get(listed) or [])
    # The entity the read names is the one the acting call names.
    assert spec.entity_arg == "model"
    assert conn.config["focus_spec"]["entity_field"] == "model"


def test_odoo_seam_shows_the_example_by_its_id_only() -> None:
    raw = _manifest()[1].config["record_lookup"]
    assert "example_label" not in raw
    assert raw["example_args"]["fields"] == ["id"]


def test_odoo_seam_declares_no_schema_resource() -> None:
    """The fields resource is formatted text, so no schema seam (Step 1)."""
    spec = lookup_spec(_manifest()[1].config)
    assert spec is not None and spec.schema_resource is None
    text = (_FIXTURES / "fields_resource.txt").read_text()
    try:
        json.loads(text)
    except ValueError:
        pass
    else:  # pragma: no cover - the shape changed: revisit the seam
        raise AssertionError("the fields resource is JSON now; declare schema_resource")


def test_odoo_seam_reads_the_recorded_shapes() -> None:
    conn = _manifest()[1]
    spec = lookup_spec(conn.config)
    assert spec is not None
    search = json.loads((_FIXTURES / "search_records.json").read_text())
    assert spec.example_id is not None
    example = dig(search, spec.example_id.split("."))
    assert example == 412
    cp = proposed_check_path(
        spec,
        conn.config["focus_spec"],
        acting_schema=_UPDATE_SCHEMA,
        entity="account.move",
        field="amount_total",
    )
    assert cp is not None
    req = read_request(cp, {"model": "account.move", "record_id": example, "values": {}})
    assert not isinstance(req, str)
    assert req.arguments == {"model": "account.move", "fields": ["amount_total"], "record_id": 412}
    output = (_FIXTURES / "get_record.json").read_text()
    value, status = read_value(cp, output, example)
    assert (status, value.value) == ("ok", 3240.0)
    # A call on another model is not this record's.
    assert read_request(cp, {"model": "res.partner", "record_id": 412}) == "not_applicable"


def test_odoo_plugin_version_bumped() -> None:
    assert manifest_version("odoo_mcp") == "1.12.0"
