"""Which data areas a tool call touches. `None` is "cannot tell" and callers
block on it, so every doubtful call here has to come out as `None`."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from oc8 import models as m
from oc8.capas.discovery import find_plugin
from oc8.capas.manifest import ToolPackConnection, parse_manifest
from oc8.capas.materialise import unbound_connection
from oc8.config import get_settings
from oc8.data_rights.areas import (
    call_areas,
    declared_areas,
    entity_area,
    is_data_system,
    unplaced_hint,
)
from tests.conftest import AppSessionFactory
from tests.connections.helpers import api, headers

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
    def areas(tool: str, model: str) -> frozenset[str] | None:
        return call_areas(odoo_conn, tool, {"model": model, "fields": ["name"]})

    assert areas("search_records", "account.move") == frozenset({"accounting"})
    assert areas("get_record", "helpdesk.ticket") == frozenset({"support"})
    assert areas("aggregate_records", "sale.order") == frozenset({"sales"})
    assert areas("update_record", "res.partner") == frozenset({"contacts"})
    assert areas("search_records", "project.task") == frozenset({"projects"})


def test_an_unlisted_model_cannot_be_placed(odoo_conn: m.McpConnection) -> None:
    assert call_areas(odoo_conn, "search_records", {"model": "x_maintenance.contract"}) is None
    assert call_areas(odoo_conn, "search_records", {"model": "mail.message"}) is None
    assert call_areas(odoo_conn, "search_records", {"model": "res.users"}) is None
    assert call_areas(odoo_conn, "search_records", {}) is None


@pytest.mark.parametrize("tool", ["call_model_method", "anything"])
def test_a_tool_the_manifest_does_not_classify_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str
) -> None:
    assert call_areas(odoo_conn, tool, {"model": "res.partner"}) is None


FILES = [
    ("read_attachment", {"attachment_id": 42}),
    ("read_attachment", {"uri": "odoo://attachment/42"}),
    ("list_record_attachments", {"model": "res.partner", "record_id": 7}),
    (
        "upload_attachment",
        {"model": "res.partner", "record_id": 7, "name": "a.txt", "data": "eA=="},
    ),
]


@pytest.mark.parametrize(("tool", "arguments"), FILES)
def test_a_file_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    assert call_areas(odoo_conn, tool, arguments) is None
    # No other arguments would help, so nothing says so.
    assert entity_area(odoo_conn, tool, arguments) is None
    assert unplaced_hint(odoo_conn, tool, arguments) is None


def _stored_before(conn: m.McpConnection) -> m.McpConnection:
    """A row an earlier version made: another bridge, and none of the seams."""
    old = {"command": "uvx", "args": ["mcp-server-odoo==0.9.0"]}
    names = {k: v for k, v in conn.config.items() if k in ("_plugin_name", "_connection_key")}
    assert len(names) == 2
    return _row({**names, **old})


BULK: list[tuple[str, dict[str, Any]]] = [
    ("create_records", {"records": [{"name": "a"}, {"name": "b"}]}),
    ("update_records", {"updates": [{"id": 1, "values": {"name": "a"}}]}),
    ("update_records", {"record_ids": [1, 2], "values": {"name": "a"}}),
]


@pytest.mark.parametrize("stored_before", [False, True])
@pytest.mark.parametrize(("tool", "arguments"), BULK)
def test_a_bulk_call_touches_what_its_single_calls_touch(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any], stored_before: bool
) -> None:
    conn = _stored_before(odoo_conn) if stored_before else odoo_conn
    for model, area in (("res.partner", "contacts"), ("sale.order", "sales")):
        assert call_areas(conn, tool, {"model": model, **arguments}) == frozenset({area})
    assert call_areas(conn, tool, {"model": "mail.message", **arguments}) is None


def test_one_entry_of_a_bulk_call_adds_its_area(odoo_conn: m.McpConnection) -> None:
    entries: list[dict[str, Any]] = [{"name": "a"}, {"name": "b", "phone": "1"}]
    call = {"model": "crm.lead", "records": entries}
    assert call_areas(odoo_conn, "create_records", call) == frozenset({"sales", "contacts"})
    call = {"model": "crm.lead", "records": entries[:1]}
    assert call_areas(odoo_conn, "create_records", call) == frozenset({"sales"})


@pytest.mark.parametrize("stored_before", [False, True])
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        # One entry too far among others.
        ("create_records", {"records": [{"name": "a"}, {"credit_limit": 1}]}),
        ("create_records", {"records": [{"name": "a"}, {"child_ids": [[4, 9]]}]}),
        ("create_records", {"records": [{"name": "a"}, {"child_ids": False}]}),
        ("update_records", {"updates": [{"id": 1, "values": {"credit_limit": 1}}]}),
        (
            "update_records",
            {
                "updates": [
                    {"id": 1, "values": {"name": "a"}},
                    {"id": 2, "values": {"category_id": [[6, 0, [9]]]}},
                ]
            },
        ),
        ("update_records", {"record_ids": [1, 2], "values": {"credit_limit": 1}}),
        # Unclear, or with more than the single call may have.
        ("create_records", {"records": []}),
        ("create_records", {"records": [{"name": "a"}, "b"]}),
        ("create_records", {"records": '[{"name": "a"}]'}),
        ("create_records", {}),
        ("create_records", {"records": [{"name": "a"}], "values": {"name": "b"}}),
        ("create_records", {"records": [{"name": "a"}], "context": {"lang": "de_DE"}}),
        ("create_records", {"records": [{"name": "a"}], "surprise": 1}),
        ("update_records", {"record_ids": [1], "values": {"name": "a"}, "updates": []}),
        ("update_records", {"updates": [{"id": 1, "values": {"name": "a"}, "context": {}}]}),
        ("update_records", {"updates": [{"id": 1, "values": {"name": "a"}}], "record_id": 2}),
        ("update_records", {"record_ids": [1], "values": {"name": "a"}, "context": {"a": 1}}),
    ],
)
def test_a_bulk_call_with_one_entry_too_far_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any], stored_before: bool
) -> None:
    conn = _stored_before(odoo_conn) if stored_before else odoo_conn
    assert call_areas(conn, tool, {"model": "res.partner", **arguments}) is None


def test_the_hint_for_a_bulk_call(odoo_conn: m.McpConnection) -> None:
    call: dict[str, Any] = {"model": "res.partner", "records": [{"credit_limit": 991}]}
    hint = unplaced_hint(odoo_conn, "create_records", call)
    assert hint is not None
    assert "email" in hint and "`context`" in hint and "991" not in hint
    unclear = {"model": "res.partner", "record_ids": [1], "updates": [{"id": 991}]}
    hint = unplaced_hint(odoo_conn, "update_records", unclear)
    assert hint is not None
    assert "exactly one of record_ids, updates" in hint and "991" not in hint


def test_metadata_tools_touch_no_area(odoo_conn: m.McpConnection) -> None:
    fields = {"model": "account.move", "attributes": ["string"]}
    assert call_areas(odoo_conn, "get_fields", fields) == frozenset()
    assert call_areas(odoo_conn, "list_models", {}) == frozenset()
    assert call_areas(odoo_conn, "list_resource_templates", {}) == frozenset()


def test_whose_login_it_is_cannot_be_placed(odoo_conn: m.McpConnection) -> None:
    """The answer names a person and the companies, so it is no metadata."""
    assert call_areas(odoo_conn, "get_current_context", {}) is None
    assert unplaced_hint(odoo_conn, "get_current_context", {}) is None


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
        {"domain": ["&", ["id", ">", 1.5], ["name", "ilike", "Dr. a.b"]]},
        {"domain": [["email", "in", ["a@b.de", "c@d.org"]], ["id", "in", []]]},
        {"domain": None, "order": None},
        {"domain": []},
        {"fields": '["name", "email", "phone"]'},
        {"order": "name asc, id desc", "limit": 5},
        {"order": "name desc nulls last"},
    ],
)
def test_an_ordinary_search_is_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", "fields": ["name", "email"], **arguments}
    assert call_areas(odoo_conn, "search_records", call) == frozenset({"contacts"})


@pytest.mark.parametrize(
    ("model", "fields", "domain", "area"),
    [
        (
            "res.partner",
            ["id", "display_name", "name", "email", "phone", "city", "country_id", "user_id"],
            [["is_company", "=", True], ["name", "ilike", "acme"]],
            "contacts",
        ),
        (
            "sale.order",
            ["name", "partner_id", "state", "date_order", "amount_total", "user_id", "order_line"],
            [["state", "in", ["sale", "draft"]], ["partner_id", "=", 7]],
            "sales",
        ),
        (
            "account.move",
            ["name", "partner_id", "invoice_date", "amount_total", "amount_residual", "state"],
            [["move_type", "=", "out_invoice"], ["payment_state", "!=", "paid"]],
            "accounting",
        ),
        (
            "helpdesk.ticket",
            ["name", "stage_id", "priority", "team_id", "user_id", "partner_id", "create_date"],
            [["stage_id", "=", 1], ["partner_id", "!=", False]],
            "support",
        ),
        (
            "project.task",
            ["name", "project_id", "stage_id", "user_ids", "date_deadline"],
            [["project_id", "=", 3], ["date_deadline", "<", "2026-01-01"]],
            "projects",
        ),
    ],
)
def test_ordinary_reads_with_listed_fields_work(
    odoo_conn: m.McpConnection, model: str, fields: list[str], domain: list[Any], area: str
) -> None:
    read = {"model": model, "fields": fields, "domain": domain, "order": "id desc"}
    assert call_areas(odoo_conn, "search_records", read) == frozenset({area})
    get = {"model": model, "record_id": 4, "fields": fields}
    assert call_areas(odoo_conn, "get_record", get) == frozenset({area})


@pytest.mark.parametrize(
    "arguments",
    [
        {"groupby": ["date_order:month"], "aggregates": ["amount_total:sum"]},
        {"groupby": "partner_id", "aggregates": ["__count", "amount_total:avg"]},
        {"groupby": '["user_id"]', "order": "amount_total:sum desc"},
        {"groupby": ["state"], "order": "__count desc"},
        {},
    ],
)
def test_an_aggregate_over_listed_fields_is_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "sale.order", **arguments}
    assert call_areas(odoo_conn, "aggregate_records", call) == frozenset({"sales"})


@pytest.mark.parametrize(
    "arguments",
    [
        {"fields": ["name", "total_invoiced"]},
        {"fields": ["invoice_ids"]},
        {"fields": '["invoice_ids"]'},
        {"fields": ["name,invoice_ids"]},
        {"fields": ["__all__"]},
        {"fields": '["__all__"]'},
        {"fields": ["*"]},
        {"domain": [["invoice_ids", "!=", False]]},
        {"domain": [["invoice_ids", "=", "INV/2026/001"]]},
        {"domain": json.dumps([["invoice_ids", "!=", False]])},
        {"domain": [["total_invoiced", ">", 0]]},
        {"order": "total_invoiced desc"},
        {"order": "name asc, credit desc"},
        {"groupby": ["invoice_ids"]},
        {"groupby": "total_invoiced"},
        {"aggregates": ["credit:sum"]},
    ],
)
def test_a_field_that_is_not_listed_cannot_be_placed(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", "fields": ["name"], **arguments}
    assert call_areas(odoo_conn, "search_records", call) is None


@pytest.mark.parametrize("tool", ["search_records", "get_record"])
@pytest.mark.parametrize(
    "arguments",
    [{}, {"fields": None}, {"fields": []}, {"fields": "[]"}, {"fields": "name"}, {"fields": ""}],
)
def test_a_read_that_names_no_field_list_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    assert call_areas(odoo_conn, tool, {"model": "res.partner", **arguments}) is None


@pytest.mark.parametrize("tool", ["create_record", "update_record"])
@pytest.mark.parametrize(
    "values",
    [
        {"name": "Acme", "email": "a@b.de", "active": True, "parent_id": 3},
        {"name": "Acme [EU]", "parent_id": False, "website": None, "zip": "12.345"},
        '{"name": "Acme", "user_id": 4}',
    ],
)
def test_a_write_of_listed_fields_is_placed(
    odoo_conn: m.McpConnection, tool: str, values: Any
) -> None:
    call = {"model": "res.partner", "values": values}
    assert call_areas(odoo_conn, tool, call) == frozenset({"contacts"})


@pytest.mark.parametrize("tool", ["create_record", "update_record"])
@pytest.mark.parametrize(
    "values",
    [
        {"name": "Acme", "bank_ids": [1]},
        {"credit_limit": 100},
        # Relation commands: create, update, delete, unlink, link, clear, replace.
        {"child_ids": [[0, 0, {"name": "x"}]]},
        {"child_ids": [[1, 5, {"name": "x"}]]},
        {"child_ids": [[2, 5]]},
        {"child_ids": [[3, 5]]},
        {"child_ids": [[4, 5]]},
        {"child_ids": [[5]]},
        {"child_ids": [[6, 0, [1, 2]]]},
        '{"child_ids": [[2, 5]]}',
        # A plain id list moves records too.
        {"child_ids": [5, 6]},
        {"category_id": []},
        {"name": {"a": 1}},
        '{"total_invoiced": 1}',
        "{'name': 'Acme'}",
        [{"name": "Acme"}],
        "name",
    ],
)
def test_a_write_that_cannot_be_read_as_listed_values_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str, values: Any
) -> None:
    call = {"model": "res.partner", "values": values}
    assert call_areas(odoo_conn, tool, call) is None


def test_a_write_of_nested_order_lines_cannot_be_placed(odoo_conn: m.McpConnection) -> None:
    lines = [[0, 0, {"product_id": 1, "product_uom_qty": 2}]]
    call = {"model": "sale.order", "values": {"partner_id": 1, "order_line": lines}}
    assert call_areas(odoo_conn, "create_record", call) is None


def test_the_hint_names_the_entity_and_its_fields(odoo_conn: m.McpConnection) -> None:
    call = {"model": "res.partner", "fields": ["total_invoiced"]}
    hint = unplaced_hint(odoo_conn, "search_records", call)
    assert hint is not None
    assert "res.partner" in hint
    assert "email" in hint
    assert "`fields`" in hint
    # Built from the manifest and the call's entity only.
    assert "total_invoiced" not in hint
    other = {"model": "res.partner", "domain": [["name", "=", "secret customer"]]}
    assert unplaced_hint(odoo_conn, "search_records", other) == hint


def test_an_aggregate_hint_asks_for_no_field_list(odoo_conn: m.McpConnection) -> None:
    call = {"model": "sale.order", "groupby": ["margin"]}
    hint = unplaced_hint(odoo_conn, "aggregate_records", call)
    assert hint is not None
    assert "amount_total" in hint
    assert "`fields`" not in hint


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("search_records", {"model": "mail.message", "fields": ["body"]}),
        ("search_records", {"model": "x_maintenance.contract"}),
        ("search_records", {}),
        ("call_model_method", {"model": "res.partner"}),
        ("search_records", {"model": "res.partner", "fields": ["name"]}),
        ("list_models", {}),
    ],
)
def test_no_hint_when_other_fields_would_not_help(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    assert unplaced_hint(odoo_conn, tool, arguments) is None


def test_no_hint_without_a_mapping(plain_conn: m.McpConnection) -> None:
    assert unplaced_hint(plain_conn, "anything", {}) is None


def _odoo_fields() -> dict[str, list[str]]:
    found = find_plugin("odoo_mcp")
    assert found is not None and found.manifest is not None
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    return pack.connections[0].data_fields


@pytest.mark.parametrize(
    ("entities", "forbidden"),
    [
        # Nowhere: margins, cost prices, bank data, salaries, access tokens,
        # and no way from another area into a sales order.
        (
            "",
            r"margin|cost|purchase_price|standard_price|bank|iban|salary|wage|token|password|sale_",
        ),
        # Outside accounting: nothing about invoices or money received.
        (r"(?!account\.)", r"invoice|payment|paid|credit|debit|residual"),
        # Nothing of another area summed up or counted on a contact.
        (r"res\.partner", r"total|amount|revenue|count(?!ry)|order|ticket|task|opportunit|lead"),
        (r"(helpdesk|project)\.", r"order|amount|price|revenue"),
    ],
)
def test_the_odoo_field_list_leaves_other_areas_out(entities: str, forbidden: str) -> None:
    checked = {e: f for e, f in _odoo_fields().items() if re.match(entities, e)}
    assert checked
    found = [(e, f) for e, fields in checked.items() for f in fields if re.search(forbidden, f)]
    assert found == []


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"data_fields": {"a.b": []}},
        {"data_fields": {"a.b": ["name"], "c.d": ["name"]}},
        {"data_fields": {"a.b": ["__all__"]}},
        {"data_fields": {"a.b": ["partner_id.name"]}},
        {"data_fields": {"a.b": ["name"]}, "field_list_arguments": {"serch": "fields"}},
        {"data_fields": {"a.b": ["name"]}, "field_list_arguments": {"search": "feilds"}},
    ],
)
def test_the_manifest_refuses_an_incomplete_mapping(extra: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "name": "x",
        "server_url": "",
        "scopes": {"read": ["search"]},
        "path_arguments": ["fields"],
        "data_areas": {"a.b": "sales"},
    }
    ToolPackConnection(
        **base, data_fields={"a.b": ["name"]}, field_list_arguments={"search": "fields"}
    )
    with pytest.raises(ValidationError):
        ToolPackConnection(**{**base, **extra})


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


@pytest.mark.parametrize(
    "condition",
    [
        ["partner_id", "ilike", "a@b.de"],
        ["partner_id", "=", "Acme"],
        ["partner_id", "=like", "Ac%"],
        ["partner_id", "=ilike", "acme"],
        ["partner_id", "not ilike", "x"],
        ["partner_id", "in", ["Acme"]],
        ["partner_id", "in", [1, "Acme"]],
        ["partner_id", "=", True],
        ["partner_id", "=", 1.5],
        ["partner_id", "=?", 3],
        ["partner_id", ">", 3],
        ["partner_id", "child_of", 3],
        ["partner_id", "parent_of", [3]],
        ["partner_id", "ilike", 3],
        ["user_id", "ilike", "admin"],
        ["order_line", "ilike", "chair"],
    ],
)
def test_a_relation_is_filtered_by_id_only(
    odoo_conn: m.McpConnection, condition: list[Any]
) -> None:
    for domain in ([condition], json.dumps([condition])):
        call = {"model": "sale.order", "fields": ["name"], "domain": domain}
        assert call_areas(odoo_conn, "search_records", call) is None
        assert call_areas(odoo_conn, "aggregate_records", {**call, "fields": None}) is None


@pytest.mark.parametrize(
    "condition",
    [
        ["partner_id", "=", 7],
        ["partner_id", "!=", False],
        ["partner_id", "=", None],
        ["partner_id", "in", [7, 8]],
        ["partner_id", "not in", []],
        ["user_id", "in", False],
    ],
)
def test_a_relation_filtered_by_id_is_placed(
    odoo_conn: m.McpConnection, condition: list[Any]
) -> None:
    call = {"model": "sale.order", "fields": ["name"], "domain": [condition]}
    assert call_areas(odoo_conn, "search_records", call) == frozenset({"sales"})


@pytest.mark.parametrize(
    "arguments",
    [{"order": "partner_id"}, {"order": "name asc, user_id desc"}],
)
@pytest.mark.parametrize("tool", ["search_records", "aggregate_records"])
def test_a_relation_cannot_be_sorted_by(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    call = {"model": "sale.order", **arguments}
    if tool == "search_records":
        call["fields"] = ["name"]
    assert call_areas(odoo_conn, tool, call) is None


def test_a_relation_can_still_be_grouped_by(odoo_conn: m.McpConnection) -> None:
    call = {"model": "sale.order", "groupby": ["partner_id"], "aggregates": ["user_id:array_agg"]}
    assert call_areas(odoo_conn, "aggregate_records", call) == frozenset({"sales"})


def test_every_odoo_relation_field_is_marked() -> None:
    found = find_plugin("odoo_mcp")
    assert found is not None and found.manifest is not None
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    conn = pack.connections[0]
    unmarked = [
        (entity, name)
        for entity, names in conn.data_fields.items()
        for name in names
        # `order_line` and `title` are relations without the usual suffix.
        if (name.endswith(("_id", "_ids")) or name in ("order_line", "title"))
        and name not in conn.relation_fields.get(entity, [])
    ]
    assert unmarked == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("post_message", {"attachment_ids": [5]}),
        ("post_message", {"partner_ids": [5]}),
        ("post_message", {"attachment_ids": "[5]"}),
        ("post_message", {"partner_ids": 5}),
        ("search_records", {"context": {"allowed_company_ids": [2]}}),
        ("update_record", {"context": '{"active_test": false}'}),
        # Arguments the manifest covers by no list.
        ("post_message", {"email_to": "x@y.de"}),
        ("search_records", {"field_names": ["total_invoiced"]}),
        ("delete_record", {"record_ids": [1, 2]}),
        ("update_record", {"updates": []}),
        ("get_record", {"surprise": None}),
    ],
)
def test_a_refused_or_unknown_argument_cannot_be_placed(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", "record_id": 1, "fields": ["name"], **arguments}
    if tool not in ("search_records", "get_record"):
        del call["fields"]
    assert call_areas(odoo_conn, tool, call) is None


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "post_message",
            {
                "record_id": 1,
                "body": "Hello [there]",
                "subtype": "comment",
                "message_type": "comment",
                "body_is_html": False,
                "subject": "Re: offer",
                "attachment_ids": None,
                "partner_ids": [],
            },
        ),
        ("delete_record", {"record_id": 1}),
        ("search_records", {"fields": ["name"], "limit": 5, "offset": 10, "context": None}),
        ("update_record", {"record_id": 1, "values": {"name": "x"}, "context": {}}),
    ],
)
def test_the_ordinary_arguments_of_every_tool_pass(
    odoo_conn: m.McpConnection, tool: str, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", **arguments}
    assert call_areas(odoo_conn, tool, call) == frozenset({"contacts"})


def test_the_hint_says_to_filter_a_relation_by_id(odoo_conn: m.McpConnection) -> None:
    call = {"model": "sale.order", "fields": ["name"], "domain": [["partner_id", "ilike", "acme"]]}
    hint = unplaced_hint(odoo_conn, "search_records", call)
    assert hint is not None
    assert "look the record up first and filter by its id" in hint
    assert "partner_id" in hint
    assert "acme" not in hint


def test_the_hint_names_the_refused_arguments(odoo_conn: m.McpConnection) -> None:
    call = {"model": "res.partner", "record_id": 1, "body": "x", "attachment_ids": [991]}
    hint = unplaced_hint(odoo_conn, "post_message", call)
    assert hint is not None
    assert "`attachment_ids`" in hint and "`partner_ids`" in hint
    assert "991" not in hint


@pytest.mark.parametrize(
    "extra",
    [
        {"relation_fields": {"a.b": ["owner_id"]}},
        {"relation_fields": {"c.d": ["name"]}},
        {"sort_arguments": ["order"]},
        {"refused_arguments": {"serch": ["context"]}},
        {"metadata_tools": ["serch"]},
        {"unplaceable_tools": ["serch"]},
        {"metadata_tools": ["search"], "unplaceable_tools": ["search"]},
    ],
)
def test_the_manifest_refuses_a_mismatched_rule(extra: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "name": "x",
        "server_url": "",
        "scopes": {"read": ["search"]},
        "path_arguments": ["fields"],
        "data_areas": {"a.b": "sales"},
        "data_fields": {"a.b": ["name"]},
    }
    ToolPackConnection(
        **base,
        relation_fields={"a.b": ["name"]},
        sort_arguments=["fields"],
        refused_arguments={"search": ["context"]},
    )
    with pytest.raises(ValidationError):
        ToolPackConnection(**{**base, **extra})


def test_the_manifest_refuses_unplaceable_tools_without_areas() -> None:
    """Without `data_areas` the whole system is one area, so the list would
    protect nothing."""
    base: dict[str, Any] = {"name": "x", "server_url": "", "scopes": {"read": ["search"]}}
    ToolPackConnection(**base)
    with pytest.raises(ValidationError, match="unplaceable_tools without data_areas"):
        ToolPackConnection(**base, unplaceable_tools=["search"])


async def _wizard_row(app_session: AppSessionFactory) -> m.McpConnection:
    """A custom server as the wizard makes it: install with origin "custom",
    then enable, which materialises the row. No folder on disk."""
    tenant = uuid.uuid4()
    admin = headers(tenant, "admin@acme.test", "org_admin")
    manifest = {
        "name": "billing_api",
        "version": "1.0.0",
        "type": "tool_pack",
        "summary": "Billing.",
        "tool_pack": {
            "connections": [
                {
                    "key": "default",
                    "name": "billing_api",
                    "server_url": "https://billing.example.com",
                    "transport": "manual_http",
                    "config": {
                        "http_tools": [
                            {"name": "list_invoices", "method": "GET", "url_template": "/invoices"}
                        ]
                    },
                }
            ]
        },
    }
    async with api() as c:
        r = await c.post(
            "/api/v1/capas",
            json={"manifest": manifest, "origin": "custom", "trustLevel": "community"},
            headers=admin,
        )
        assert r.status_code == 201, r.text
        r = await c.post(
            f"/api/v1/capas/{r.json()['pluginId']}/enable",
            json={"grantedPermissions": []},
            headers=admin,
        )
        assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        row: m.McpConnection = (await db.execute(select(m.McpConnection))).scalar_one()
    return row


@pytest.mark.asyncio
async def test_a_custom_server_from_the_wizard_is_one_area(
    app_session: AppSessionFactory,
) -> None:
    row = await _wizard_row(app_session)
    assert row.config["_plugin_name"] == "billing_api"
    assert call_areas(row, "list_invoices", {}) == frozenset({"all"})
    assert declared_areas(row) == ["all"]
    assert is_data_system(row)


@pytest.mark.asyncio
async def test_enabling_again_marks_a_row_made_before_the_mark(
    app_session: AppSessionFactory,
) -> None:
    row = await _wizard_row(app_session)
    tenant = row.tenant_id
    admin = headers(tenant, "admin@acme.test", "org_admin")
    async with app_session(tenant) as db:
        stored = await db.get(m.McpConnection, row.id)
        assert stored is not None
        stored.config = {k: v for k, v in stored.config.items() if k != "_custom_capa"}
        capa_id = (await db.execute(select(m.Capa.id))).scalar_one()
    async with api() as c:
        r = await c.post(
            f"/api/v1/capas/{capa_id}/enable", json={"grantedPermissions": []}, headers=admin
        )
        assert r.status_code == 200, r.text
    async with app_session(tenant) as db:
        stored = await db.get(m.McpConnection, row.id)
        assert stored is not None
        assert declared_areas(stored) == ["all"]


def test_the_custom_mark_cannot_open_a_mapped_system(odoo_conn: m.McpConnection) -> None:
    odoo_conn.config = {**odoo_conn.config, "_custom_capa": True}
    assert call_areas(odoo_conn, "search_records", {"model": "account.move"}) is None
    assert declared_areas(odoo_conn) != ["all"]


@pytest.mark.parametrize("mark", [None, "true", 1])
def test_only_the_servers_own_mark_makes_a_capa_custom(mark: Any) -> None:
    conn = _row({"_plugin_name": "gone", "_connection_key": "default", "_custom_capa": mark})
    assert call_areas(conn, "anything", {}) is None
    assert declared_areas(conn) == []


def test_a_manifest_cannot_bring_the_custom_mark() -> None:
    found = find_plugin("jira_mcp")
    assert found is not None and found.manifest is not None
    manifest = parse_manifest(found.manifest)
    assert manifest.tool_pack is not None
    conn = manifest.tool_pack.connections[0]
    conn.config = {**conn.config, "_custom_capa": True}
    row = unbound_connection(tenant_id=uuid.uuid4(), manifest=manifest, conn=conn)
    assert "_custom_capa" not in row.config


@pytest.mark.parametrize(
    ("model", "values"),
    [
        ("sale.order", {"order_line": False}),
        ("sale.order", {"order_line": None}),
        ("account.move", {"invoice_line_ids": None}),
        ("res.partner", {"child_ids": False}),
        ("res.partner", {"category_id": False}),
        ("res.partner", {"name": "x", "category_id": 3}),
        ("project.task", {"user_ids": 4}),
        ("helpdesk.ticket", {"tag_ids": ""}),
    ],
)
def test_a_to_many_field_is_never_written(
    odoo_conn: m.McpConnection, model: str, values: dict[str, Any]
) -> None:
    for tool in ("create_record", "update_record"):
        assert call_areas(odoo_conn, tool, {"model": model, "values": values}) is None


def test_a_many_to_one_can_still_be_emptied(odoo_conn: m.McpConnection) -> None:
    call = {"model": "res.partner", "values": {"parent_id": False, "user_id": None}}
    assert call_areas(odoo_conn, "update_record", call) == frozenset({"contacts"})


def test_the_hint_says_to_many_fields_are_read_only(odoo_conn: m.McpConnection) -> None:
    call = {"model": "sale.order", "values": {"order_line": False}}
    hint = unplaced_hint(odoo_conn, "update_record", call)
    assert hint is not None
    assert "order_line can be read, not written" in hint


def test_every_odoo_to_many_field_is_declared() -> None:
    found = find_plugin("odoo_mcp")
    assert found is not None and found.manifest is not None
    pack = parse_manifest(found.manifest).tool_pack
    assert pack is not None
    conn = pack.connections[0]
    undeclared = [
        (entity, name)
        for entity, names in conn.data_fields.items()
        for name in names
        # A contact's `category_id` is a many2many despite its name.
        if (
            name.endswith("_ids")
            or name == "order_line"
            or (entity, name) == ("res.partner", "category_id")
        )
        and name not in conn.to_many_fields.get(entity, [])
    ]
    assert undeclared == []


@pytest.mark.parametrize(
    "row_focus",
    [{"entity_field": "subject"}, None],
    ids=["tampered", "missing"],
)
def test_the_entity_is_read_as_the_manifest_says(
    odoo_conn: m.McpConnection, row_focus: dict[str, str] | None
) -> None:
    config = {k: v for k, v in odoo_conn.config.items() if k != "focus_spec"}
    if row_focus is not None:
        config["focus_spec"] = row_focus
    odoo_conn.config = config
    call = {"model": "account.move", "subject": "res.partner", "record_id": 1, "body": "x"}
    assert call_areas(odoo_conn, "delete_record", {"model": "account.move"}) == frozenset(
        {"accounting"}
    )
    # `subject` is the message's subject, never the entity.
    assert call_areas(odoo_conn, "post_message", call) == frozenset({"accounting"})


_LEAD_COPIES = ["contact_name", "partner_name", "email_from", "phone", "city", "country_id"]
_TICKET_COPIES = ["partner_name", "partner_email", "partner_phone"]


@pytest.mark.parametrize(
    ("model", "field", "area"),
    [("crm.lead", f, "sales") for f in _LEAD_COPIES]
    + [("helpdesk.ticket", f, "support") for f in _TICKET_COPIES],
)
def test_copied_contact_details_need_contacts_too(
    odoo_conn: m.McpConnection, model: str, field: str, area: str
) -> None:
    both = frozenset({area, "contacts"})
    read = {"model": model, "fields": ["name", field]}
    assert call_areas(odoo_conn, "search_records", read) == both
    assert call_areas(odoo_conn, "get_record", {**read, "record_id": 1}) == both
    filtered = {"model": model, "fields": ["name"], "domain": [[field, "!=", False]]}
    assert call_areas(odoo_conn, "search_records", filtered) == both
    grouped = {"model": model, "groupby": [field]}
    assert call_areas(odoo_conn, "aggregate_records", grouped) == both
    if field != "country_id":
        ordered = {"model": model, "fields": ["name"], "order": f"{field} desc"}
        assert call_areas(odoo_conn, "search_records", ordered) == both
    written = {"model": model, "values": {field: False}}
    assert call_areas(odoo_conn, "update_record", written) == both
    assert call_areas(odoo_conn, "create_record", written) == both
    plain = {"model": model, "fields": ["name"]}
    assert call_areas(odoo_conn, "search_records", plain) == frozenset({area})


@pytest.mark.parametrize(
    "fields", [[""], [" "], ["&"], ["|", "!"], [["name", "=", 1]], ["name asc"], ["name, email"]]
)
def test_only_field_names_count_as_a_field_list(
    odoo_conn: m.McpConnection, fields: list[Any]
) -> None:
    call = {"model": "res.partner", "fields": fields}
    assert call_areas(odoo_conn, "search_records", call) is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"groupby": ["name desc"]},
        {"groupby": ""},
        {"groupby": ["&"]},
        {"aggregates": ["id:count desc"]},
        {"domain": ["name"]},
        {"domain": "name"},
        {"domain": ""},
    ],
)
def test_each_argument_takes_only_its_own_syntax(
    odoo_conn: m.McpConnection, arguments: dict[str, Any]
) -> None:
    call = {"model": "res.partner", **arguments}
    assert call_areas(odoo_conn, "aggregate_records", call) is None


@pytest.mark.parametrize(
    "extra",
    [
        {"to_many_fields": {"a.b": ["name"]}},
        {"filter_arguments": ["domain"]},
        {"field_areas": {"a.b": {"other": "contacts"}}},
        {"field_areas": {"c.d": {"name": "contacts"}}},
        {"field_areas": {"a.b": {"name": "secret"}}},
    ],
)
def test_the_manifest_refuses_a_mismatched_field_rule(extra: dict[str, Any]) -> None:
    base: dict[str, Any] = {
        "name": "x",
        "server_url": "",
        "scopes": {"read": ["search"]},
        "path_arguments": ["fields"],
        "data_areas": {"a.b": "sales"},
        "data_fields": {"a.b": ["name", "owner_id"]},
        "relation_fields": {"a.b": ["owner_id"]},
    }
    ToolPackConnection(
        **base,
        to_many_fields={"a.b": ["owner_id"]},
        filter_arguments=["fields"],
        field_areas={"a.b": {"name": "contacts"}},
    )
    with pytest.raises(ValidationError):
        ToolPackConnection(**{**base, **extra})


def test_an_approver_cannot_edit_what_decides_the_areas() -> None:
    """An approved call may run with another text than it was asked with, under
    the rights of whoever asked. No argument an approver may change says which
    entity, field or filter the call uses."""
    from oc8.capas.discovery import discover_plugins
    from oc8.capas.manifest import parse_manifest
    from oc8.runtime.approval_resume import EDITABLE_KEYS

    mapped = 0
    for plugin in discover_plugins():
        pack = parse_manifest(plugin.manifest).tool_pack if plugin.manifest else None
        for conn in pack.connections if pack is not None else []:
            if not conn.data_areas:
                continue
            mapped += 1
            focus = conn.config.get("focus_spec") or {}
            deciding = {
                focus.get("entity_field"),
                *conn.path_arguments,
                *conn.filter_arguments,
                *conn.sort_arguments,
                *conn.value_arguments,
                *conn.field_list_arguments.values(),
                *(name for names in conn.refused_arguments.values() for name in names),
                *(
                    seam.get(key)
                    for seam in (conn.config.get("bulk_tools") or {}).values()
                    for key in ("items", "ids")
                ),
            }
            assert not deciding & EDITABLE_KEYS, plugin.name
    assert mapped
