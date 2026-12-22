"""Which data areas a tool call touches. `None` is "cannot tell" and callers
block on it, so every doubtful call here has to come out as `None`."""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.capas.materialise import unbound_connection
from oc8.config import get_settings
from oc8.data_rights.areas import call_areas, declared_areas, is_data_system

_REPO_CAPAS = Path(__file__).resolve().parents[3] / "capas"


@pytest.fixture(autouse=True)
def _real_capas_path(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    monkeypatch.setenv("OC8_CAPAS_PATH", str(_REPO_CAPAS))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _shipped(plugin: str) -> m.McpConnection:
    """The row a shipped tool pack materialises, built from the real manifest."""
    found = find_plugin(plugin)
    assert found is not None and found.manifest is not None, plugin
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    return unbound_connection(
        tenant_id=uuid.uuid4(), manifest=manifest, conn=manifest.tool_pack.connections[0]
    )


def _row(config: dict[str, Any]) -> m.McpConnection:
    return m.McpConnection(
        tenant_id=uuid.uuid4(), name="x", server_url="", transport="stdio", config=config
    )


@pytest.fixture
def odoo_conn() -> m.McpConnection:
    return _shipped("odoo_mcp")


@pytest.fixture
def plain_conn() -> m.McpConnection:
    """A custom MCP server: no capa, no mapping."""
    return _row({})


def test_odoo_models_map_to_areas(odoo_conn: m.McpConnection) -> None:
    assert call_areas(odoo_conn, "search_records", {"model": "account.move"}) == frozenset(
        {"accounting"}
    )
    assert call_areas(odoo_conn, "get_record", {"model": "helpdesk.ticket"}) == frozenset(
        {"support"}
    )
    assert call_areas(odoo_conn, "aggregate_records", {"model": "sale.order"}) == frozenset(
        {"sales"}
    )
    assert call_areas(odoo_conn, "update_record", {"model": "res.partner"}) == frozenset(
        {"contacts"}
    )
    assert call_areas(odoo_conn, "search_records", {"model": "project.task"}) == frozenset(
        {"projects"}
    )


def test_an_unlisted_model_cannot_be_placed(odoo_conn: m.McpConnection) -> None:
    assert call_areas(odoo_conn, "search_records", {"model": "x_maintenance.contract"}) is None
    assert call_areas(odoo_conn, "search_records", {"model": "mail.message"}) is None
    assert call_areas(odoo_conn, "search_records", {"model": "res.users"}) is None
    assert call_areas(odoo_conn, "search_records", {}) is None


@pytest.mark.parametrize("tool", ["call_model_method", "list_record_attachments", "anything"])
def test_a_tool_the_manifest_does_not_classify_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str
) -> None:
    assert call_areas(odoo_conn, tool, {"model": "res.partner"}) is None


def test_metadata_tools_touch_no_area(odoo_conn: m.McpConnection) -> None:
    assert call_areas(odoo_conn, "list_models", {}) == frozenset()
    assert call_areas(odoo_conn, "list_resource_templates", {}) == frozenset()


def test_a_system_without_a_mapping_is_one_area(plain_conn: m.McpConnection) -> None:
    assert call_areas(plain_conn, "anything", {}) == frozenset({"all"})
    assert call_areas(_shipped("jira_mcp"), "anything", {"domain": "a.b"}) == frozenset({"all"})


@pytest.mark.parametrize(
    "config",
    [
        {"_plugin_name": "no_such_capa", "_connection_key": "primary"},
        {"_plugin_name": "odoo_mcp", "_connection_key": "no_such_key"},
    ],
)
def test_a_capa_row_whose_manifest_is_gone_cannot_be_placed(config: dict[str, Any]) -> None:
    conn = _row(config)
    assert call_areas(conn, "search_records", {"model": "res.partner"}) is None
    assert declared_areas(conn) == []
    assert is_data_system(conn)


@pytest.mark.parametrize(
    "arguments",
    [
        {"domain": [["partner_id.invoice_ids.amount_total", ">", 100]]},
        {"domain": ["|", ["name", "=", "a"], ["partner_id.name", "=", "b"]]},
        {"domain": json.dumps([["partner_id.name", "=", "b"]])},
        {"fields": ["name", "email", "partner_id.name"]},
        {"fields": '["name", "partner_id.name"]'},
        {"order": "partner_id.name desc"},
        {"groupby": ["partner_id.country_id"]},
        {"groupby": "partner_id.country_id"},
        {"aggregates": ["partner_id.credit:sum"]},
    ],
)
def test_a_dotted_path_cannot_be_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", **arguments}
    assert call_areas(odoo_conn, "search_records", call) is None


@pytest.mark.parametrize(
    "arguments",
    [
        # A sub-domain reaches the related model without a single dot.
        {"domain": [["invoice_ids", "any", [["amount_total", ">", 100]]]]},
        {"domain": '[["invoice_ids", "not any", [["state", "=", "draft"]]]]'},
        # Not JSON: what it names cannot be read.
        {"domain": "[('partner_id.name', '=', 'b')]"},
        {"domain": '#\n[("partner_id.name", "=", "b")]'},
        {"domain": "[" * 100_000},
        {"fields": '["name"'},
        # Not a shape a path argument takes.
        {"domain": {"partner_id.name": "b"}},
        {"domain": ["email", "=", "a@b.de"]},
        {"domain": [["name", "="]]},
        {"fields": [["partner_id.name"]]},
        {"fields": [1]},
    ],
)
def test_what_cannot_be_read_as_paths_cannot_be_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", **arguments}
    assert call_areas(odoo_conn, "search_records", call) is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"domain": [["email", "=", "a@b.de"]]},
        {"domain": json.dumps([["email", "=", "a@b.de"]])},
        {"domain": ["&", ["credit_limit", ">", 1.5], ["name", "ilike", "Dr. a.b"]]},
        {"domain": [["email", "in", ["a@b.de", "c@d.org"]], ["id", "in", []]]},
        {"domain": None, "fields": None, "order": None},
        {"domain": [], "fields": ["__all__"]},
        {"fields": '["name", "email", "phone"]'},
        {"order": "name asc, id desc", "limit": 5},
        {"groupby": ["create_date:month"], "aggregates": ["__count", "credit_limit:sum"]},
    ],
)
def test_an_ordinary_search_is_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", **arguments}
    assert call_areas(odoo_conn, "search_records", call) == frozenset({"contacts"})


def test_declared_areas(odoo_conn: m.McpConnection, plain_conn: m.McpConnection) -> None:
    assert declared_areas(odoo_conn) == [
        "contacts",
        "sales",
        "accounting",
        "support",
        "projects",
    ]
    assert declared_areas(plain_conn) == ["all"]
    assert declared_areas(_shipped("jira_mcp")) == ["all"]


def test_what_counts_as_a_data_system(
    odoo_conn: m.McpConnection, plain_conn: m.McpConnection
) -> None:
    assert is_data_system(odoo_conn)  # logs in with a credential type
    assert is_data_system(_shipped("microsoft365"))  # logs in with OAuth
    assert is_data_system(plain_conn)  # a custom server


def test_a_shipped_tool_without_a_login_is_no_data_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = find_plugin("jira_mcp")
    assert found is not None and found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    manifest.tool_pack.connections[0].credential_type = ""
    monkeypatch.setattr("oc8.capas.manifest.parse_manifest", lambda _raw: manifest)
    assert not is_data_system(_row({"_plugin_name": "jira_mcp", "_connection_key": "primary"}))


def test_the_manifest_refuses_an_unknown_area() -> None:
    with pytest.raises(ValidationError):
        ToolPackConnection(name="x", server_url="", data_areas={"a.b": "secret"})
