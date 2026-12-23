"""The write tools of oc8's own Odoo bridge.

`FakeBackend` stands in for the connection layer and writes down everything it
is asked to do. What happens on the wire when a connection is lost is tested
with the real layer against `odoo_module_server`, over real sockets.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)
CONTRACT = Path(__file__).resolve().parent / "fixtures" / "bridge_contract"


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path[:0] = [str(PLUGIN_ROOT), TESTS]

from mcp_bridge import config, module_backend, reads, transport, writes  # noqa: E402
from mcp_bridge.errors import (  # noqa: E402
    OdooAccessDenied,
    OdooError,
    OdooLoginRefused,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooNotStarted,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
    WriteOutcomeUnknown,
)
from odoo_module_server import (  # noqa: E402
    DB,
    KEY,
    LOGIN,
    Drop,
    FakeOdoo,
    Reply,
    Request,
    fault,
    ok,
    rpc,
)

sys.path.remove(TESTS)
sys.path.remove(str(PLUGIN_ROOT))
_evict()

PARTNER, TAG, ATTACHMENT = "res.partner", "res.partner.category", "ir.attachment"
ORDER, LINE, TAX, SUB, OFF = "sale.order", "sale.order.line", "account.tax", "x.sub", "x.off"
_NAME = "oc8 contract 20260101-000000"
NAMES = {
    900001: _NAME,
    900002: f"{_NAME} archived",
    900003: f"{_NAME}, {_NAME} child 1",
    900004: f"{_NAME}, {_NAME} child 2",
    910001: f"{_NAME} tag",
}


def f(kind: str, relation: str | None = None, **more: Any) -> dict[str, Any]:
    entry = {"type": kind, "string": kind, "readonly": False, "store": True}
    return entry | ({"relation": relation} if relation else {}) | more


COMMON = {
    "id": f("integer", readonly=True),
    "display_name": f("char", readonly=True, store=False),
    "name": f("char"),
    "write_date": f("datetime", readonly=True),
}
#: Properties: each project defines those of its tasks.
TASK, PROJECT = "project.task", "project.project"
VARIANT, TEMPLATE, DOCUMENT = "product.product", "product.template", "x.document"
#: Looks like a variant, but its fields are related ones and not delegated.
LOOKALIKE = "x.lookalike"
FIELDS: dict[str, dict[str, Any]] = {
    PARTNER: {
        **COMMON,
        "active": f("boolean"),
        "is_company": f("boolean"),
        "ref": f("char"),
        "image_1920": f("binary"),
        "parent_id": f("many2one", PARTNER),
        "category_id": f("many2many", TAG),
        "message_ids": f("one2many", "mail.message"),
    },
    TAG: {**COMMON, "color": f("integer")},
    ORDER: {
        **COMMON,
        "partner_id": f("many2one", PARTNER),
        "order_line": f("one2many", LINE),
        "off_ids": f("one2many", OFF),
        "tag_ids": f("many2many", TAG),
        "off_tag_ids": f("many2many", OFF),
        "date_order": f("datetime"),
        "day": f("date"),
        "amount": f("float", readonly=True, store=False),
        "state": f("selection", readonly=True),
        "parent_path": f("char"),
        "message_ids": f("one2many", "mail.message"),
    },
    LINE: {
        **COMMON,
        "product_uom_qty": f("float"),
        "order_id": f("many2one", ORDER),
        "start": f("datetime"),
        "total": f("float", readonly=True, store=False),
        "tax_ids": f("many2many", TAX),
        "sub_ids": f("one2many", SUB),
    },
    SUB: {**COMMON, "sub_ids": f("one2many", SUB)},
    ATTACHMENT: {
        **COMMON,
        "res_model": f("char"),
        "res_id": f("many2one_reference"),
        "res_field": f("char"),
        "public": f("boolean"),
        "access_token": f("char"),
    },
    DOCUMENT: {
        **COMMON,
        "file_id": f("many2one", ATTACHMENT),
        "file_ids": f("many2many", ATTACHMENT),
        "own_file_ids": f("one2many", ATTACHMENT),
        "child_ids": f("one2many", DOCUMENT),
        "ref": f("reference"),
    },
    TASK: {
        **COMMON,
        "project_id": f("many2one", PROJECT),
        "child_ids": f("one2many", TASK, relation_field="parent_id"),
        "props": f(
            "properties", definition_record="project_id", definition_record_field="props_def"
        ),
    },
    PROJECT: {
        **COMMON,
        "props_def": f("properties_definition"),
        "task_ids": f("one2many", TASK, relation_field="project_id"),
        "seen_ids": f("one2many", TASK),
        "tmpl_ids": f("one2many", TEMPLATE, relation_field="project_id"),
    },
    VARIANT: {
        **COMMON,
        "product_tmpl_id": f("many2one", TEMPLATE, required=True),
        "other_id": f("many2one", TEMPLATE),
        # The same list under another name, and one of a record that is optional.
        "renamed_ids": f("one2many", LINE, related="product_tmpl_id.line_ids", store=False),
        "other_ids": f("one2many", LINE, related="other_id.other_ids", store=False),
        "far_ids": f("one2many", LINE, related="product_tmpl_id.x_id.far_ids", store=False),
        "code": f("char", related="product_tmpl_id.code", readonly=True, store=False),
        "stock": f("float", related="product_tmpl_id.stock", readonly=True, store=False),
        "other_code": f("char", related="other_id.other_code", readonly=True, store=False),
        "line_ids": f("one2many", LINE, related="product_tmpl_id.line_ids", store=False),
        "tag_ids": f("many2many", TAG, related="product_tmpl_id.tag_ids", store=False),
        "own_ids": f("one2many", LINE),
        "project_id": f("many2one", PROJECT, related="product_tmpl_id.project_id", store=False),
        "props": f(
            "properties",
            related="product_tmpl_id.props",
            store=False,
            definition_record="project_id",
            definition_record_field="props_def",
        ),
        "variant_ids": f("one2many", VARIANT, related="product_tmpl_id.variant_ids", store=False),
    },
    TEMPLATE: {
        **COMMON,
        "code": f("char", readonly=True),
        "other_code": f("char", readonly=True),
        "stock": f("float", readonly=True, store=False),
        "line_ids": f("one2many", LINE, relation_field="tmpl_id"),
        "variant_ids": f("one2many", VARIANT, relation_field="product_tmpl_id"),
        "used_by_ids": f("one2many", VARIANT, relation_field="other_id"),
        "project_id": f("many2one", PROJECT),
        "props": f(
            "properties", definition_record="project_id", definition_record_field="props_def"
        ),
    },
}
FIELDS[LOOKALIKE] = FIELDS[VARIANT]
DEFINITIONS = [
    {"name": "note", "type": "char"},
    {"name": "tags", "type": "tags"},
    {"name": "who", "type": "many2one", "comodel": PARTNER},
    {"name": "many", "type": "many2many", "comodel": PARTNER},
    {"name": "closed", "type": "many2one", "comodel": OFF},
    {"name": "nowhere", "type": "many2one"},
    {"name": "file", "type": "many2one", "comodel": ATTACHMENT},
    {"name": "odd", "type": "matrix"},
    {"name": "when", "type": "datetime"},
    {"name": "folded", "type": "separator"},
]
ALL = frozenset({"read", "write", "create", "unlink"})
KEEP = ALL - {"unlink"}


class FakeBackend:
    """A `Backend`. `answers` replaces what one method answers: a value, an
    error to raise, or a function of the call's arguments."""

    guards_related = False

    def __init__(self) -> None:
        self.access: dict[str, frozenset[str]] = {
            PARTNER: KEEP,
            TAG: KEEP,
            ORDER: KEEP,
            LINE: KEEP,
            TAX: KEEP,
            SUB: KEEP,
            TASK: KEEP,
            PROJECT: KEEP,
            VARIANT: KEEP,
            LOOKALIKE: KEEP,
            TEMPLATE: KEEP,
            ATTACHMENT: KEEP,
            DOCUMENT: KEEP,
            "account.account": frozenset({"read", "create"}),
        }
        self.off = {"ir.ui.menu", OFF, "mail.message"}
        self.names: dict[int, Any] = dict(NAMES)
        self.rows: dict[str, dict[int, dict[str, Any]]] = {
            PARTNER: {3: {"partner_share": False}, 4: {"partner_share": True}},
            ATTACHMENT: {
                5: {"res_model": False},
                6: {"res_model": PARTNER},
                7: {"res_model": OFF},
            },
            PROJECT: {1: {"props_def": DEFINITIONS}},
            TASK: {i: _task() for i in (6, 900001)},
        }
        self.answers: dict[str, Any] = {}
        self.calls: list[tuple[str, str, list[Any], dict[str, Any]]] = []
        self.changes: list[tuple[str, str, list[Any], dict[str, Any]]] = []
        self.checked: set[tuple[str, str]] = set()

    async def call(
        self,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        write: bool,
        start_by: float | None = None,
    ) -> Any:
        assert (start_by is not None) is write
        if start_by is not None and writes._now() > start_by:
            raise OdooNotStarted
        needed = {"create": "create", "unlink": "unlink", "write": "write", "message_post": "write"}
        assert write is (method in needed), f"{method} was sent with write={write}"
        if method != "fields_get":
            operation = needed.get(method, "read")
            assert (model, operation) in self.checked, f"{model}.{method} without an access check"
        sent = json.loads(json.dumps([args, kwargs]))
        self.calls.append((model, method, *sent))
        if write:
            self.changes.append((model, method, *sent))
        answer = self.answers.get(method, getattr(self, f"_{method}", True))
        if callable(answer):
            answer = answer(model, args, kwargs)
            if asyncio.iscoroutine(answer):
                answer = await answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _fields_get(self, model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        return FIELDS[model]

    def _search(self, model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        (((field, operator, ids),),) = args
        if model == PROJECT and field == "props_def":
            return list(self.rows[PROJECT])
        assert (field, operator) == ("id", "in")
        return sorted(i for i in ids if i in self.names)

    def _read(self, model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        ids, fields = args
        if fields != ["display_name"]:
            rows = self.rows[model]
            if model == ATTACHMENT:
                rows = {i: {"res_id": False, "res_field": False} | row for i, row in rows.items()}
            return [{"id": i} | {n: rows[i][n] for n in fields} for i in ids if i in rows]
        return [{"id": i, "display_name": self.names[i]} for i in ids if i in self.names]

    async def check_access(self, model: str, operation: str) -> None:
        self.checked.add((model, operation))
        if model in self.off:
            raise OdooAccessDenied(f"Access denied: Model '{model}' is not enabled for MCP access.")
        if model not in self.access:
            raise OdooRefused(f"Model '{model}' not found in Odoo instance.")
        if operation not in self.access[model]:
            raise OdooAccessDenied(
                f"Access denied: Operation '{operation}' not allowed on model '{model}'"
            )

    async def operations(self, model: str) -> dict[str, bool]:
        raise NotImplementedError

    async def models(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def user_id(self) -> int:
        raise NotImplementedError

    def record_url(self, model: str, record_id: int) -> str:
        return f"https://odoo.example.com/odoo/{model}/{record_id}"

    async def check_sendable(self, values: Any) -> None:
        if "\x00" in json.dumps(values, ensure_ascii=False).replace("\\u0000", "\x00"):
            raise OdooRefused("A text contains control characters, which Odoo cannot store.")

    async def aclose(self) -> None: ...


@pytest.fixture
def odoo() -> FakeBackend:
    return FakeBackend()


# ---- the recorded contract ---------------------------------------------------

#: How many records or updates the shown one stands for.
SENT_101 = {"create_records__over_100", "update_records__over_100"}
SENT_101 |= {"update_records__per_record_over_100"}
#: What Odoo answers besides names and field lists.
_NO_PARENT = OdooRefused(
    "Odoo error: Record does not exist or has been deleted. (Record: res.partner(999999999,))"
)
_NO_CHATTER = OdooMethodMissing(
    "Odoo error: The method 'res.partner.category.message_post' does not exist"
)
ANSWERS: dict[str, dict[str, Any]] = {
    "create_record__missing_relation": {"create": _NO_PARENT},
    "create_records__one_missing_relation": {"create": _NO_PARENT},
    "update_record__missing_relation": {"write": _NO_PARENT},
    "post_message__model_without_chatter": {"message_post": _NO_CHATTER},
}
#: Cases that differ on purpose; each has a test of its own.
OWN_TEST = {
    "update_records__per_record": "0.9.0 cannot do it on this module; ours writes one by one",
    "update_records__per_record_one_missing_relation": "the first is written, the second fails",
}
TOOLS = (
    "create_record",
    "create_records",
    "update_record",
    "update_records",
    "delete_record",
    "post_message",
)
RECORDED = sorted(
    path.stem for path in CONTRACT.glob("*__*.json") if path.stem.split("__")[0] in TOOLS
)


def _case(name: str) -> dict[str, Any]:
    case = json.loads((CONTRACT / f"{name}.json").read_text(encoding="utf-8"))
    given = case["arguments"]
    if name in SENT_101:
        assert "101" in case["normalised"]
        if "record_ids" in given:
            given["record_ids"] = list(range(1, 102))
        elif "updates" in given:
            given["updates"] = [{"id": i, "values": {"ref": "x"}} for i in range(1, 102)]
        else:
            given["records"] = [{"name": f"bulk {i}"} for i in range(101)]
    assert isinstance(case, dict)
    return case


async def _run(odoo: Any, tool: str, arguments: dict[str, Any]) -> Any:
    """The result, or the text of the error as the server will word it."""
    try:
        result = await getattr(writes, tool)(odoo, **arguments)
    except OdooError as exc:
        return f"Error executing tool {tool}: {exc}"
    return json.loads(json.dumps(result))


def _created_ids(case: dict[str, Any]) -> Any:
    if case["is_error"]:
        return None
    result = case["result"]
    if "message_id" in result:
        return result["message_id"]
    return [r["id"] for r in result["records"]] if "records" in result else result["record"]["id"]


def _expected_changes(name: str, case: dict[str, Any]) -> list[Any]:
    """The one request that changes something, in full; none for a refusal."""
    given, tool = case["arguments"], case["tool"]
    if case["is_error"] and name not in ANSWERS:
        return []
    model = given["model"]
    if tool == "create_record":
        return [(model, "create", [given["values"]], {})]
    if tool == "create_records":
        return [(model, "create", [given["records"]], {})]
    if tool == "update_record":
        return [(model, "write", [[given["record_id"]], given["values"]], {})]
    if tool == "update_records":
        return [(model, "write", [list(dict.fromkeys(given["record_ids"])), given["values"]], {})]
    message = {
        "body": given["body"] if given.get("body_is_html") else BODIES[name],
        "body_is_html": True,
        "message_type": "comment",
        "subtype_xmlid": "mail.mt_note",
    }
    if "subject" in given:
        message["subject"] = given["subject"]
    return [(model, "message_post", [given["record_id"]], message)]


BODIES = {
    "post_message__model_without_chatter": "<p>oc8 contract</p>",
    "post_message__plain_text": "<p>oc8 contract &lt;b&gt;note&lt;/b&gt; &amp; more<br>second line"
    "<br><br>third</p>",
}


def test_every_case_with_its_own_test_is_recorded() -> None:
    assert OWN_TEST.keys() | ANSWERS.keys() | SENT_101 | BODIES.keys() <= set(RECORDED)
    assert len(RECORDED) == 55


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [name for name in RECORDED if name not in OWN_TEST])
async def test_the_result_is_the_recorded_one(odoo: FakeBackend, name: str) -> None:
    case = _case(name)
    odoo.answers = {"create": _created_ids(case), "message_post": _created_ids(case)}
    odoo.answers |= ANSWERS.get(name, {})
    expected = case["result"]
    if isinstance(expected, str):
        expected = re.sub(r", User: \d+", "", expected)  # nobody's business
    assert await _run(odoo, case["tool"], case["arguments"]) == expected
    assert odoo.changes == _expected_changes(name, case)


@pytest.mark.asyncio
async def test_updates_with_values_of_their_own_are_written(odoo: FakeBackend) -> None:
    case = _case("update_records__per_record")
    result = await _run(odoo, case["tool"], case["arguments"])
    assert result == {
        "success": True,
        "updated_count": 2,
        "records": [{"id": i, "display_name": NAMES[i]} for i in (900003, 900004)],
        "message": "Successfully updated 2 res.partner record(s)",
    }
    assert odoo.changes == [
        (PARTNER, "write", [[900003], {"ref": "oc8 contract one"}], {}),
        (PARTNER, "write", [[900004], {"ref": "oc8 contract two"}], {}),
    ]


@pytest.mark.asyncio
async def test_a_partly_done_update_says_so(odoo: FakeBackend) -> None:
    case = _case("update_records__per_record_one_missing_relation")
    odoo.answers["write"] = lambda model, args, kwargs: (
        _NO_PARENT if "parent_id" in args[1] else True
    )
    result = await _run(odoo, case["tool"], case["arguments"])
    assert result.pop("message").startswith("Only 1 of 2 res.partner records were updated.")
    assert result == {
        "success": False,
        "updated_count": 1,
        "records": [{"id": 900003}],
        "failed": {"id": 900004, "outcome": "not_changed", "reason": str(_NO_PARENT)},
        "not_tried": [],
    }


@pytest.mark.asyncio
async def test_a_deleted_record_is_named(odoo: FakeBackend) -> None:
    """Not in the fixtures, since the recorded system allows no deleting. The
    texts are what 0.9.0 answers where it is allowed."""
    odoo.access[PARTNER] = ALL
    assert await writes.delete_record(odoo, PARTNER, 900001) == {
        "success": True,
        "deleted_id": 900001,
        "deleted_name": _NAME,
        "message": f"Successfully deleted res.partner record '{_NAME}' (ID: 900001)",
    }
    assert odoo.changes == [(PARTNER, "unlink", [[900001]], {})]
    odoo.names[900001] = False
    assert (await writes.delete_record(odoo, PARTNER, 900001))["deleted_name"] == "ID 900001"
    with pytest.raises(OdooRefused, match=r"Record not found: res\.partner with ID 5$"):
        await writes.delete_record(odoo, PARTNER, 5)
    assert len(odoo.changes) == 2


@pytest.mark.asyncio
async def test_the_context_reaches_every_request(odoo: FakeBackend) -> None:
    context = {"lang": "de_DE", "allowed_company_ids": [2]}
    with_context = {"context": context}
    odoo.answers["create"] = lambda model, args, kwargs: (
        [900003, 900004] if isinstance(args[0], list) else 900003
    )
    row = {"ref": "x"}
    await writes.create_record(odoo, PARTNER, row, context)
    await writes.create_records(odoo, PARTNER, [row, row], context)
    await writes.update_record(odoo, PARTNER, 900003, row, context)
    await writes.update_records(odoo, PARTNER, [900003], row, context=context)
    await writes.update_records(
        odoo, PARTNER, updates=[{"id": 900003, "values": row}], context=context
    )
    assert len(odoo.changes) == 5
    for _, method, _, kwargs in odoo.calls:
        if method == "search":  # archived records can be changed as well
            assert kwargs == {"context": {**context, "active_test": False}}
        elif method != "fields_get":
            assert kwargs == with_context
    with pytest.raises(OdooRefused, match="Unknown context key"):
        await writes.create_record(odoo, PARTNER, row, {"default_parent_id": 1})


# ---- nothing is changed by a refused call ------------------------------------

ONE = {"ref": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("create_record", {"values": {"nope": 1, "zz": 1}}, "Invalid fields 'nope', 'zz'"),
        ("create_record", {"values": {"parent_id": True}}, "got True"),
        ("create_record", {"values": {"parent_id": 0}}, "takes a record id or false, got 0"),
        ("create_record", {"values": {"parent_id": -5}}, "takes a record id or false, got -5"),
        ("create_record", {"values": {"parent_id": 2**31}}, "takes a record id or false"),
        (
            "update_records",
            {"updates": [{"id": 900001, "values": ONE}, {"id": 5, "values": ONE, "contxt": {}}]},
            "Update 1: unknown key 'contxt'",
        ),
        ("create_record", {"values": {"parent_id": 3.0}}, "takes a record id"),
        ("create_record", {"values": {"parent_id": [3, "Jane"]}}, "Pass 3, not the [id, name]"),
        ("create_records", {"records": [ONE, {"parent_id": "x"}]}, "records[1].parent_id"),
        ("create_records", {"records": [ONE, "text"]}, "Record 1: provide"),
        ("update_record", {"record_id": 0, "values": ONE}, "Invalid record ID 0"),
        ("update_record", {"record_id": True, "values": ONE}, "Invalid record ID True"),
        ("update_record", {"record_id": 2**31, "values": ONE}, "Invalid record ID"),
        ("update_records", {"record_ids": [900001, 0], "values": ONE}, "Invalid record ID 0"),
        ("update_records", {"record_ids": [900001], "values": {}}, "No values provided"),
        ("update_records", {"values": ONE}, "Provide record_ids with values"),
        ("update_records", {"values": ONE, "updates": []}, "not both"),
        ("update_records", {"updates": [{"id": "5", "values": ONE}]}, "Update 0: provide"),
        ("update_records", {"updates": [{"id": 5, "values": {}}]}, "Update 0: provide"),
        ("update_records", {"updates": ["5"]}, "Update 0: provide"),
        ("update_records", {"updates": [{"id": -5, "values": ONE}]}, "Invalid record ID -5"),
        (
            "update_records",
            {"updates": [{"id": 900001, "values": ONE}, {"id": 900003, "values": {"ref": "\0"}}]},
            "control characters",
        ),
        (
            "update_records",
            {"updates": [{"id": 900001, "values": ONE}, {"id": 5, "values": {"parent_id": "x"}}]},
            "updates[1].values.parent_id",
        ),
        ("delete_record", {"record_id": 0}, "not allowed on model"),
        ("post_message", {"record_id": 0, "body": "x"}, "Invalid record ID 0"),
        ("post_message", {"record_id": 900001, "body": " \n"}, "body must not be empty"),
        (
            "post_message",
            {"record_id": 900001, "body": "x", "subtype": "mail"},
            "subtype must be 'note' or 'comment', got 'mail'",
        ),
        (
            "post_message",
            {"record_id": 900001, "body": "x", "message_type": "email"},
            "message_type must be 'comment' or 'notification', got 'email'",
        ),
        (
            "post_message",
            {"record_id": 900001, "body": "x", "partner_ids": [0]},
            "Invalid record ID 0",
        ),
        (
            "post_message",
            {"record_id": 900001, "body": "x", "attachment_ids": [99]},
            "Record(s) not found: ir.attachment with ID(s) [99]",
        ),
    ],
)
async def test_a_refused_call_has_changed_nothing(
    odoo: FakeBackend, tool: str, arguments: dict[str, Any], message: str
) -> None:
    with pytest.raises(OdooRefused, match=re.escape(message)):
        await getattr(writes, tool)(odoo, PARTNER, **arguments)
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "operation"),
    [
        ("create_record", {"values": ONE}, "create"),
        ("create_records", {"records": [ONE]}, "create"),
        ("update_record", {"record_id": 900001, "values": ONE}, "write"),
        ("update_records", {"record_ids": [900001], "values": ONE}, "write"),
        ("update_records", {"updates": [{"id": 900001, "values": ONE}]}, "write"),
        ("delete_record", {"record_id": 900001}, "unlink"),
        ("post_message", {"record_id": 900001, "body": "x"}, "write"),
    ],
)
async def test_each_tool_needs_its_operation(
    odoo: FakeBackend, tool: str, arguments: dict[str, Any], operation: str
) -> None:
    odoo.access[PARTNER] = ALL - {operation}
    with pytest.raises(OdooAccessDenied, match=f"Operation '{operation}' not allowed on model"):
        await getattr(writes, tool)(odoo, PARTNER, **arguments)
    assert odoo.calls == []


@pytest.mark.asyncio
async def test_100_records_are_allowed(odoo: FakeBackend) -> None:
    odoo.names = {i: str(i) for i in range(1, 101)}
    ids = list(odoo.names)
    odoo.answers["create"] = ids
    made = await writes.create_records(odoo, PARTNER, [ONE] * 100)
    shared = await writes.update_records(odoo, PARTNER, [*ids, *ids], ONE)
    each = await writes.update_records(
        odoo, PARTNER, updates=[{"id": i, "values": ONE} for i in ids]
    )
    assert (made["created_count"], shared["updated_count"], each["updated_count"]) == (100,) * 3
    assert [method for _, method, _, _ in odoo.changes] == ["create"] + ["write"] * 101


# ---- records inside records --------------------------------------------------

NEW, CHANGE = [0, 0, {"name": "l"}], [1, 3, {"name": "l"}]
#: Per command: what it needs on the linked model of a one2many, of a many2many.
COMMANDS: dict[str, tuple[Any, set[str], set[str]]] = {
    "create": ([NEW], {"create"}, {"create"}),
    "change": ([CHANGE], {"write"}, {"write"}),
    "delete": ([[2, 3, 0]], {"unlink"}, {"unlink"}),
    "delete, short": ([[2, 3]], {"unlink"}, {"unlink"}),
    "remove": ([[3, 3, 0]], {"write", "unlink"}, set()),
    "add": ([[4, 3, 0]], {"write"}, set()),
    "clear": ([[5, 0, 0]], {"write", "unlink"}, set()),
    "clear, short": ([[5]], {"write", "unlink"}, set()),
    "replace": ([[6, 0, [3]]], {"write", "unlink"}, set()),
    "replace by nothing": ([[6, 0, []]], {"write", "unlink"}, set()),
    "ids": ([3, 4], {"write", "unlink"}, set()),
    "no command": ([], set(), set()),
    "hidden behind others": ([NEW, CHANGE, [2, 3]], {"create", "write", "unlink"}, ALL - {"read"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["create", "write", "unlink", None])
@pytest.mark.parametrize("field", ["order_line", "tag_ids"])
@pytest.mark.parametrize("name", COMMANDS)
async def test_a_command_needs_the_right_for_what_it_does(
    odoo: FakeBackend, name: str, field: str, missing: str | None
) -> None:
    value, *needs = COMMANDS[name]
    needed = needs[field == "tag_ids"]
    linked = TAG if field == "tag_ids" else LINE
    odoo.access[linked] = ALL - {missing}
    tools: list[tuple[str, dict[str, Any], str]] = [
        ("update_record", {"record_id": 900001, "values": {field: value}}, "values"),
        ("update_records", {"record_ids": [900001], "values": {field: value}}, "values"),
        (
            "update_records",
            {"updates": [{"id": 900001, "values": {field: value}}]},
            "updates[0].values",
        ),
    ]
    for tool, arguments, where in tools:
        odoo.changes.clear()
        if missing in needed:
            refusal = rf"^Access denied: {re.escape(where)}\.{field} would .* {linked} records\. "
            with pytest.raises(OdooAccessDenied, match=refusal + f"Operation '{missing}'"):
                await getattr(writes, tool)(odoo, ORDER, **arguments)
            assert odoo.changes == []
        else:
            await getattr(writes, tool)(odoo, ORDER, **arguments)
            ((_, _, (_, sent), _),) = odoo.changes
            assert sent == {field: value}


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, None])
@pytest.mark.parametrize("nested", [False, True])
async def test_a_list_of_records_is_emptied_by_the_command_only(
    odoo: FakeBackend, empty: Any, nested: bool
) -> None:
    """Whoever checks the call from outside sees that [[5]] deletes. `false`
    looks like any empty value there, so it is refused with every right."""
    odoo.access |= {LINE: ALL, SUB: ALL, TAG: ALL}

    def values(value: Any) -> dict[str, Any]:
        return {"order_line": [[1, 3, {"sub_ids": value}]]} if nested else {"order_line": value}

    for send in _ways(odoo, ORDER)[2:]:
        odoo.changes.clear()
        with pytest.raises(OdooRefused, match=r"(order_line|sub_ids): .*Pass \[\[5\]\] to empty"):
            await send(values(empty))
        assert odoo.changes == []
        await send(values([[5]]))
        ((_, _, (_, sent), _),) = odoo.changes
        assert sent == values([[5]])
        # Links in a table of their own: no record is deleted with them.
        odoo.changes.clear()
        await send({"tag_ids": empty})
        ((_, _, (_, sent), _),) = odoo.changes
        assert sent == {"tag_ids": empty}


@pytest.mark.asyncio
async def test_a_quotation_with_lines_can_be_created_without_the_right_to_delete(
    odoo: FakeBackend,
) -> None:
    values = {
        "partner_id": 900001,
        "tag_ids": [[6, 0, [910001]]],
        "off_tag_ids": [[4, 3]],
        "off_ids": False,
        "order_line": [
            [0, 0, {"name": "a", "product_uom_qty": 2, "tax_ids": [[6, 0, [1]]], "sub_ids": []}],
            [0, "virtual_1", {"name": "b", "tax_ids": [[5, 0, 0]], "sub_ids": None}],
        ],
    }
    odoo.answers["create"] = [900001]
    await writes.create_record(odoo, ORDER, values)
    await writes.create_records(odoo, ORDER, [values])
    assert [args for _, _, args, _ in odoo.changes] == [[values], [[values]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [[[2, 3]], [[3, 3]], [[5]], [[6, 0, [3]]], [3], [[5], NEW]])
async def test_creating_with_a_deleting_command_needs_the_right_as_well(
    odoo: FakeBackend, value: Any
) -> None:
    for tool, arguments, where in (
        ("create_record", {"values": {"order_line": value}}, "values"),
        ("create_records", {"records": [ONE_ORDER, {"order_line": value}]}, "records[1]"),
    ):
        with pytest.raises(OdooAccessDenied) as caught:
            await getattr(writes, tool)(odoo, ORDER, **arguments)
        assert str(caught.value).startswith(f"Access denied: {where}.order_line would ")
        assert "Operation 'unlink' not allowed on model 'sale.order.line'." in str(caught.value)
    assert odoo.changes == []


ONE_ORDER = {"name": "x"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"order_line": [[1, 3, {"sub_ids": [[2, 4]]}]]},
        {"order_line": [[1, 3, {"sub_ids": [[5]]}]]},
        {"order_line": [[0, 0, {"sub_ids": [[2, 4]]}]]},
        {"order_line": [[0, 0, {"sub_ids": [[1, 4, {"sub_ids": [[5]]}]]}]]},
        {"order_line": [NEW, [0, 0, {"sub_ids": [[0, 0, {"sub_ids": [[3, 4]]}]]}]]},
    ],
)
async def test_a_delete_is_found_however_deep_it_is(
    odoo: FakeBackend, values: dict[str, Any]
) -> None:
    odoo.access[LINE] = ALL
    with pytest.raises(OdooAccessDenied, match=r"sub_ids would .*delete x\.sub records"):
        await writes.update_record(odoo, ORDER, 900001, values)
    assert odoo.changes == []
    odoo.access[SUB] = ALL
    await writes.update_record(odoo, ORDER, 900001, values)
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
async def test_an_empty_list_deletes_only_where_records_can_already_be(odoo: FakeBackend) -> None:
    """A new record inside a change has none yet; one changed inside a new
    record may."""
    await writes.update_record(odoo, ORDER, 900001, {"order_line": [[0, 0, {"sub_ids": False}]]})
    assert len(odoo.changes) == 1
    with pytest.raises(OdooAccessDenied, match=r"would change or delete x\.sub records"):
        await writes.create_record(odoo, ORDER, {"order_line": [[1, 3, {"sub_ids": [[5]]}]]})
    odoo.access[SUB] = ALL
    with pytest.raises(OdooRefused, match=r"Pass \[\[5\]\] to empty"):
        await writes.create_record(odoo, ORDER, {"order_line": [[1, 3, {"sub_ids": False}]]})
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [NEW, CHANGE, [2, 3], [3, 3], [4, 3], [5], [6, 0, [3]]])
async def test_records_of_a_closed_model_cannot_be_changed_through_a_link(
    odoo: FakeBackend, command: list[Any]
) -> None:
    with pytest.raises(OdooAccessDenied, match=r"off_ids would .* Model 'x\.off' is not enabled"):
        await writes.update_record(odoo, ORDER, 900001, {"off_ids": [command]})
    if command[0] <= 2:
        with pytest.raises(OdooAccessDenied, match=r"off_tag_ids would"):
            await writes.update_record(odoo, ORDER, 900001, {"off_tag_ids": [command]})
        assert odoo.changes == []
    else:
        await writes.update_record(odoo, ORDER, 900001, {"off_tag_ids": [command]})
        assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        *(3, True, "text", "[[2, 3, 0]]", {"name": "l"}, [{"name": "l"}], [0], [3, "4"], [True]),
        *([[]], [3, [2, 3]], [[2, 3], 3], [[9, 0, 0]], [[-1, 3]], [["2", 3]], [["create", 0, {}]]),
        *([[2.0, 3, 0]], [[True, 3, {}]], [[2]], [[2, 0]], [[2, "3"]], [[2, [3]]], [[4, None]]),
        *([[0, 0]], [[0, 0, []]], [[1, 3]], [[1, 0, {}]], [[1, 3, 5]], [[6, 0]], [[6, 0, 3]]),
        *([[6, 0, ["3"]]], [[6, 0, [[2, 3]]]], [[2, 3, 0, 0]]),
    ],
    ids=repr,
)
async def test_a_command_that_is_not_understood_is_refused(odoo: FakeBackend, value: Any) -> None:
    """Odoo reads 2.0 as 2 and true as 1, so nothing unclear may pass."""
    odoo.access |= {LINE: ALL, TAG: ALL}
    for field in ("order_line", "tag_ids"):
        with pytest.raises(OdooRefused, match=f"Invalid value for values.{field}: it links to"):
            await writes.update_record(odoo, ORDER, 900001, {field: value})
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_nested_values_are_checked_like_the_others(odoo: FakeBackend) -> None:
    for values, message in (
        ({"nope": 1}, "Invalid field 'nope' on sale.order.line"),
        ({"order_id": "x"}, "Invalid value for values.order_line.order_id"),
    ):
        with pytest.raises(OdooRefused, match=message):
            await writes.create_record(odoo, ORDER, {"order_line": [[0, 0, values]]})
    deep: dict[str, Any] = {}
    for _ in range(30):
        deep = {"sub_ids": [[0, 0, deep]]}
    with pytest.raises(OdooRefused, match="more than 20 records inside each other"):
        await writes.create_record(odoo, SUB, deep)
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OdooLoginRefused(), OdooUnreachable(), OdooRateLimited()])
async def test_a_failed_check_is_not_a_missing_right(odoo: FakeBackend, error: OdooError) -> None:
    allowed = odoo.check_access

    async def check_access(model: str, operation: str) -> None:
        await allowed(model, operation)
        if model == LINE:
            raise error

    odoo.check_access = check_access  # type: ignore[method-assign]
    with pytest.raises(type(error)) as caught:
        await writes.update_record(odoo, ORDER, 900001, {"order_line": [NEW]})
    assert str(caught.value) == str(error)
    assert odoo.changes == []


# ---- fields Odoo does not take, and forms it does not know --------------------

#: Every way the values of a record of this model can reach Odoo.
Send = Callable[[dict[str, Any]], Any]


def _ways(odoo: FakeBackend, model: str, nested: str | None = None) -> list[Send]:
    row = {"id": 900001}
    ways: list[Send] = [
        lambda v: writes.create_record(odoo, model, v),
        lambda v: writes.create_records(odoo, model, [{"name": "x"}, v]),
        lambda v: writes.update_record(odoo, model, 900001, v),
        lambda v: writes.update_records(odoo, model, [900001], v),
        lambda v: writes.update_records(odoo, model, updates=[row | {"values": v}]),
    ]
    if nested:
        ways += [
            lambda v: writes.create_record(odoo, model, {nested: [[0, 0, v]]}),
            lambda v: writes.update_record(odoo, model, 900001, {nested: [[1, 6, v]]}),
        ]
    return ways


async def _refused_everywhere(odoo: FakeBackend, ways: list[Send], values: Any, text: str) -> None:
    for way in ways:
        with pytest.raises(OdooRefused, match=text):
            await way(values)
    assert odoo.changes == []


async def _sent_everywhere(odoo: FakeBackend, ways: list[Send], values: Any, sent: Any) -> None:
    odoo.answers["create"] = lambda model, args, kwargs: (
        [900001, 900002] if isinstance(args[0], list) else 900001
    )
    for way in ways:
        odoo.changes.clear()
        await way(values)
        ((_, _, args, _),) = odoo.changes
        assert json.dumps(sent) in json.dumps(args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        [{"name": "note", "type": "char", "value": "x", "definition_changed": True}],
        [{"name": "note", "definition_deleted": True}],
        *([], [["note", "x"]], '{"note": "x"}', '[{"name": "note"}]', False, None, 5),
        *({"nope": 1}, {"note": {"definition_changed": True}}, {"note": ["x"]}, {5: "x"}),
        *({"tags": "a"}, {"tags": [{"a": 1}]}, {"odd": 1}, {"who": [3, "Jane"]}, {"who": "3"}),
        *({"who": True}, {"who": 0}, {"many": 3}, {"many": [[6, 0, [3]]]}, {"many": [3, "4"]}),
        *({"nowhere": 3}, {"closed": 3}, {"file": 7}),
    ],
    ids=repr,
)
async def test_a_property_value_can_be_nothing_but_a_value(odoo: FakeBackend, value: Any) -> None:
    """Odoo's list form can rewrite the definition on the project, and with it
    the property of every other task."""
    await _refused_everywhere(
        odoo, _ways(odoo, TASK, "child_ids"), {"props": value}, r"\.props\b|attachment 7 belongs"
    )


@pytest.mark.asyncio
async def test_property_values_are_written(odoo: FakeBackend) -> None:
    value = {
        "folded": True,
        "note": "x",
        "tags": ["a"],
        "who": 3,
        "many": [3, 4],
        "closed": False,
        "file": 6,
    }
    await _sent_everywhere(odoo, _ways(odoo, TASK, "child_ids"), {"props": value}, value)
    empty = {"note": False, "tags": False, "who": None, "many": []}
    await _sent_everywhere(odoo, _ways(odoo, TASK, "child_ids"), {"props": empty}, empty)


def _task(**filled: Any) -> dict[str, Any]:
    """A task as `read` gives it: every property, with its definition."""
    return {
        "props": [
            d | {"string": d["name"].title(), "value": filled.get(d["name"], False)}
            for d in DEFINITIONS
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "given", "lost"),
    [
        ({"note": "a", "who": [3, "Jane"]}, {"note": "b"}, ["who"]),
        ({"note": "a", "who": [3, "Jane"], "tags": ["t"]}, {}, ["note", "tags", "who"]),
        ({"many": [[3, "Jane"]]}, {"note": "b"}, ["many"]),
        ({"closed": [9, "Secret"]}, {"note": "b"}, ["closed"]),
        ({"note": 0}, {"tags": []}, ["note"]),
        ({"odd": {"x": 1}}, {"note": "b"}, ["odd"]),
    ],
    ids=repr,
)
async def test_properties_left_out_are_not_emptied_unasked(
    odoo: FakeBackend, current: dict[str, Any], given: dict[str, Any], lost: list[str]
) -> None:
    """Odoo stores exactly what it is given, and nothing is merged."""
    odoo.rows[TASK] = {6: _task(**current), 900001: _task(**current)}
    updates = _ways(odoo, TASK, "child_ids")
    del updates[:2], updates[-2]  # the creates
    for way in updates:
        with pytest.raises(OdooRefused, match="would empty") as caught:
            await way({"props": given})
        text = str(caught.value)
        assert sorted(name for name in current if f"'{name}'" in text) == lost
        assert "pass false" in text
        assert "Secret" not in text
    assert odoo.changes == []
    on_purpose = given | dict.fromkeys(lost, False)
    await _sent_everywhere(odoo, updates, {"props": on_purpose}, on_purpose)


@pytest.mark.asyncio
async def test_a_new_record_has_no_properties_to_lose(odoo: FakeBackend) -> None:
    odoo.rows[TASK] = {}
    ways = _ways(odoo, TASK, "child_ids")
    await _sent_everywhere(odoo, [*ways[:2], ways[-2]], {"props": {"note": "x"}}, {"note": "x"})
    assert [m for m, method, args, _ in odoo.calls if args[1:] == [["props"]]] == []


@pytest.mark.asyncio
async def test_current_properties_are_read_once_and_before_any_write(odoo: FakeBackend) -> None:
    ids = [1, 2, 3]
    odoo.names |= dict.fromkeys(ids, "task")
    odoo.rows[TASK] = {i: _task() for i in ids} | {3: _task(who=[3, "Jane"])}
    full = {"props": {"note": "x", "who": False}}
    updates = [{"id": i, "values": full} for i in ids]
    lossy = {"props": {"note": "x"}}
    for arguments in (
        {"record_ids": ids, "values": lossy},
        {"updates": [*updates[:2], {"id": 3, "values": lossy}]},
    ):
        with pytest.raises(
            OdooRefused, match=r"would empty 'who' \(Who\) of project\.task record 3\b"
        ):
            await writes.update_records(odoo, TASK, **arguments)
    assert odoo.changes == []
    odoo.calls.clear()
    await writes.update_records(odoo, TASK, updates=updates)
    reads = [args for _, method, args, _ in odoo.calls if method == "read"]
    assert reads == [[ids, ["props"]], [ids, ["display_name"]]]


@pytest.mark.asyncio
async def test_what_a_record_already_has_can_be_passed_back(odoo: FakeBackend) -> None:
    """Of a link to a closed model the agent sees the id only, and leaving it
    out would empty it."""
    odoo.rows[ATTACHMENT][8] = {"res_model": OFF}
    current = {"closed": [9, "Secret"], "nowhere": [4, "x"], "file": [7, "a.pdf"], "odd": {"x": 1}}
    odoo.rows[TASK] = dict.fromkeys((6, 900001), _task(**current, folded=True))
    ways = _ways(odoo, TASK, "child_ids")
    updates = [*ways[2:5], ways[-1]]
    given = {"note": "new", "closed": 9, "nowhere": 4, "file": 7, "odd": {"x": 1}, "folded": True}
    await _sent_everywhere(odoo, updates, {"props": given}, given)
    odoo.changes.clear()
    for name, other in (("closed", 10), ("nowhere", 5), ("file", 8), ("odd", {"x": 2})):
        await _refused_everywhere(
            odoo, updates, {"props": given | {name: other}}, rf"props\.{name}|attachment 8"
        )
    # Shared values: it has to be there in every one of the records.
    odoo.names[6] = "task"
    odoo.rows[TASK][6] = _task(**current | {"closed": [10, "Secret"]}, folded=True)
    with pytest.raises(OdooAccessDenied, match=r"closed would link to 'x\.off'"):
        await writes.update_records(odoo, TASK, [900001, 6], {"props": given})
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_links_in_a_list_of_a_closed_model_can_be_kept_or_dropped(
    odoo: FakeBackend,
) -> None:
    entry = {"name": "many", "type": "many2many", "comodel": OFF, "value": [[8, "a"], [9, "b"]]}
    odoo.rows[TASK][900001] = {"props": [entry]}
    for ids in ([8, 9], [9], []):
        await writes.update_record(odoo, TASK, 900001, {"props": {"many": ids}})
    with pytest.raises(OdooAccessDenied, match="many would link to"):
        await writes.update_record(odoo, TASK, 900001, {"props": {"many": [8, 9, 10]}})
    assert len(odoo.changes) == 3
    # Files: 7 belongs to a closed model and is there already, 6 is added.
    files = entry | {"comodel": ATTACHMENT, "value": [[7, "a.pdf"]]}
    odoo.rows[TASK][900001] = {"props": [files]}
    await writes.update_record(odoo, TASK, 900001, {"props": {"many": [7, 6]}})
    assert len(odoo.changes) == 4


@pytest.mark.asyncio
async def test_current_properties_in_an_unknown_form_stop_the_write(odoo: FakeBackend) -> None:
    for form in ({"note": "x"}, "x", [["note", "x"]], [{"type": "char", "value": "x"}]):
        odoo.rows[TASK][900001] = {"props": form}
        with pytest.raises(OdooUnreachable, match="expected form"):
            await writes.update_record(odoo, TASK, 900001, {"props": {"note": "y"}})
    assert odoo.changes == []
    odoo.rows[TASK][900001] = {"props": False}
    await writes.update_record(odoo, TASK, 900001, {"props": {}})
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
async def test_a_property_the_record_does_not_have_is_refused(odoo: FakeBackend) -> None:
    """Odoo drops it without a word. That another project defines it is of no
    use to this task."""
    only_who = [e for e in _task()["props"] if e["name"] == "who"]
    odoo.rows[TASK] = {i: {"props": only_who} for i in (6, 900001)}
    ways = _ways(odoo, TASK, "child_ids")
    updates = [*ways[2:5], ways[-1]]
    for value in ("x", False):
        text = r"'note' in .*props: project\.task record \d+ does not have it.*It has 'who' \(Who\)"
        await _refused_everywhere(odoo, updates, {"props": {"note": value}}, text)
    # One of several is enough to stop them all.
    odoo.names |= {5: "a", 6: "b"}
    odoo.rows[TASK][5] = _task()
    values = {"props": {"note": "x"}}
    with pytest.raises(OdooRefused, match=r"project\.task record 6 does not have it"):
        await writes.update_records(odoo, TASK, [5, 6], values)
    with pytest.raises(OdooRefused, match=r"updates\[1\].*project\.task record 6 does not"):
        await writes.update_records(
            odoo, TASK, updates=[{"id": 5, "values": values}, {"id": 6, "values": values}]
        )
    odoo.rows[TASK][6] = {"props": False}
    with pytest.raises(OdooRefused, match=r"record 6 does not have it\. It has none"):
        await writes.update_record(odoo, TASK, 6, values)
    assert odoo.changes == []


FIVE = {"note": "x", "tags": ["a"], "who": 3, "many": [3, 4], "when": "2026-01-15 12:00:00"}


@pytest.mark.asyncio
@pytest.mark.parametrize("projects", [1, 10])
async def test_definitions_are_read_once_for_a_bulk_create(
    odoo: FakeBackend, projects: int
) -> None:
    for i in range(1, projects + 1):
        odoo.rows[PROJECT][i] = {"props_def": DEFINITIONS}
    odoo.answers["create"] = list(range(1, 101))
    records = [{"project_id": i % projects + 1, "props": FIVE} for i in range(100)]
    await writes.create_records(odoo, TASK, records)
    reads = [args for model, _, args, _ in odoo.calls if model == PROJECT]
    assert [(sorted(ids), fields) for ids, fields in reads] == [
        (list(range(1, projects + 1)), ["props_def"])
    ]


@pytest.mark.asyncio
async def test_no_properties_need_no_definitions(odoo: FakeBackend) -> None:
    odoo.answers["create"] = 900001
    await writes.create_record(odoo, TASK, {"props": {}})
    assert [method for model, method, *_ in odoo.calls if model == PROJECT] == []


@pytest.mark.asyncio
async def test_each_new_record_is_checked_against_its_own_parent(odoo: FakeBackend) -> None:
    _with_templates(odoo)
    odoo.names |= {1: "one", 2: "two"}
    good, link = {"project_id": 1, "props": {"who": 3}}, {"project_id": 2, "props": {"who": 3}}
    with pytest.raises(OdooAccessDenied, match=r"records\[1\]\.props\.who would link to"):
        await writes.create_records(odoo, TASK, [good, link])
    # Created in the lists of both projects, but only one knows the property.
    nested = {"task_ids": [[0, 0, {"props": {"note": "x"}}]]}
    with pytest.raises(OdooRefused, match=r"'note'.* does not exist"):
        await writes.update_records(odoo, PROJECT, [1, 2], nested)
    assert odoo.changes == []


def _rich_records(count: int) -> list[dict[str, Any]]:
    """Records that need every kind of look-up, each with ids of its own."""
    return [
        {
            "project_id": 1 + i % 10,
            "props": FIVE | {"file": 1000 + i},
            "child_ids": [
                [0, 0, {"project_id": 1 + i % 10, "props": FIVE | {"file": 2000 + i}}],
                [0, 0, {"props": {"file": 1000 + i}}],
                [1, 3000 + i, {"props": FIVE}],
                [1, 4000 + i, {"project_id": 1, "props": FIVE}],
            ],
        }
        for i in range(count)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["create_records", "update_records", "updates"])
async def test_a_bulk_call_sends_no_more_requests_than_a_small_one(tool: str) -> None:
    sent: list[list[tuple[str, str]]] = []
    for count in (10, 100):
        odoo = FakeBackend()
        odoo.rows[PROJECT] = {i: {"props_def": DEFINITIONS} for i in range(1, 11)}
        odoo.rows[ATTACHMENT] = {i: {"res_model": PARTNER} for i in range(1000, 2100)}
        task = {**_task(), "project_id": [1, "one"]}
        odoo.rows[TASK] = {i: task for i in (*range(1, 101), *range(3000, 4100))}
        odoo.names |= {i: "task" for i in range(1, 101)}
        ids, records = list(range(1, count + 1)), _rich_records(count)
        if tool == "create_records":
            odoo.answers["create"] = ids
            await writes.create_records(odoo, TASK, records)
        elif tool == "update_records":
            shared = {"child_ids": [c for r in records for c in r["child_ids"]]}
            await writes.update_records(odoo, TASK, ids, shared)
        else:
            updates = [
                {"id": i, "values": {**r, "project_id": 1}}
                for i, r in zip(ids, records, strict=True)
            ]
            await writes.update_records(odoo, TASK, updates=updates)
        assert len(odoo.changes) == (count if tool == "updates" else 1)
        for _, method, args, _ in odoo.calls:
            assert method != "read" or len(set(args[0])) == len(args[0])
        sent.append([(model, method) for model, method, *_ in odoo.calls if method != "write"])
    assert sent[0] == sent[1]
    assert len(sent[1]) <= 9, sent[1]


@pytest.mark.asyncio
async def test_a_time_in_a_property_is_converted_as_well(odoo: FakeBackend) -> None:
    time = "2026-01-15T12:00:00+02:00"
    given = {"note": time, "when": time}
    sent = {"note": time, "when": "2026-01-15 10:00:00"}
    await _sent_everywhere(odoo, _ways(odoo, TASK, "child_ids"), {"props": given}, sent)
    assert given["when"] == time


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["renamed_ids", "other_ids", "far_ids", "line_ids"])
@pytest.mark.parametrize("value", [[], False, [NEW], [[4, 3]], [CHANGE]], ids=repr)
async def test_a_list_of_another_record_is_replaced_by_a_create(
    odoo: FakeBackend, name: str, value: Any
) -> None:
    """Unless it is the delegated one, whose record is new as well here. Any
    other link that is not given can be filled in by Odoo, from a default or a
    computation; one given as false may be too."""
    new = [
        *_ways(odoo, VARIANT)[:2],
        lambda v: writes.create_record(odoo, TEMPLATE, {"used_by_ids": [[0, 0, v]]}),
        lambda v: writes.update_record(odoo, TEMPLATE, 900001, {"used_by_ids": [[0, 0, v]]}),
    ]
    if name == "line_ids":
        # The link goes along as false, so that no default can fill it.
        sent = {name: value, "product_tmpl_id": False}
        await _sent_everywhere(odoo, new, {name: value}, sent)
        given = {name: value}
        await new[0](given)
        assert given == {name: value}
        return
    odoo.access[LINE] = ALL
    link = "other_id" if name == "other_ids" else "product_tmpl_id"
    ways = new[:2] if name == "other_ids" else new  # in the others the list gives the link
    for values in ({name: value}, {name: value, link: False}):
        await _refused_everywhere(odoo, ways, values, f"{name}: this list can belong to an exist")
    # On a record that exists, commands do what they say.
    odoo.access[LINE] = KEEP
    if value:
        await writes.update_record(odoo, VARIANT, 900001, {name: value})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("values", "pinned"),
    [
        ({"line_ids": [NEW]}, True),
        ({"props": {"note": "x"}}, True),
        ({"project_id": 1}, True),
        ({"name": "x"}, False),
        ({"name": "x", "tag_ids": [[4, 3]], "other_id": 1}, False),
    ],
    ids=repr,
)
async def test_a_default_cannot_name_a_parent_that_was_taken_as_new(
    odoo: FakeBackend, values: dict[str, Any], pinned: bool
) -> None:
    """The link goes along as false when a check relied on it, and only then."""
    _with_templates(odoo)
    sent = {**values, "product_tmpl_id": False} if pinned else values
    ways: list[Send] = [
        lambda v: writes.create_record(odoo, VARIANT, v),
        lambda v: writes.create_records(odoo, VARIANT, [{"name": "y"}, v]),
        lambda v: writes.create_record(odoo, TEMPLATE, {"used_by_ids": [[0, 0, v]]}),
        lambda v: writes.update_record(odoo, TEMPLATE, 1, {"used_by_ids": [[0, 0, v]]}),
    ]
    given = json.dumps(values)
    await _sent_everywhere(odoo, ways, values, sent)
    assert json.dumps(values) == given
    # Neither a link that is given, nor a record that exists, is touched.
    for named in ({"product_tmpl_id": None}, {"product_tmpl_id": 1}):
        if "line_ids" not in values or not named["product_tmpl_id"]:
            await _sent_everywhere(odoo, ways[:2], {**values, **named}, {**values, **named})
    update: Send = lambda v: writes.update_record(odoo, VARIANT, 900001, v)  # noqa: E731
    await _sent_everywhere(odoo, [update], values, values)
    await _sent_everywhere(odoo, ways[1:2], values, [{"name": "y"}, sent])


Create = Callable[[FakeBackend, dict[str, Any]], Any]
#: Every way a create can name the existing template 1 of a new variant.
NAMED: dict[str, Create] = {
    "create_record": lambda o, v: writes.create_record(o, VARIANT, {"product_tmpl_id": 1, **v}),
    "field first": lambda o, v: writes.create_record(o, VARIANT, {**v, "product_tmpl_id": 1}),
    "create_records": lambda o, v: writes.create_records(
        o, VARIANT, [{"name": "x"}, {"product_tmpl_id": 1, **v}]
    ),
    "nested, at its own level": lambda o, v: writes.create_record(
        o, TEMPLATE, {"used_by_ids": [[0, 0, {"product_tmpl_id": 1, **v}]]}
    ),
    "in the list of the template": lambda o, v: writes.update_record(
        o, TEMPLATE, 1, {"variant_ids": [[0, 0, v]]}
    ),
    "in the list, naming another": lambda o, v: writes.update_records(
        o, TEMPLATE, [1], {"variant_ids": [[0, 0, {"product_tmpl_id": 2, **v}]]}
    ),
    "in the list, deeper": lambda o, v: writes.update_record(
        o, PROJECT, 900001, {"tmpl_ids": [[1, 1, {"variant_ids": [[0, 0, v]]}]]}
    ),
}
NOT_NAMED: dict[str, Create] = {
    "create_record": lambda o, v: writes.create_record(o, VARIANT, v),
    "false": lambda o, v: writes.create_record(o, VARIANT, {"product_tmpl_id": False, **v}),
    "create_records": lambda o, v: writes.create_records(o, VARIANT, [{"name": "x"}, v]),
    "another link": lambda o, v: writes.create_record(o, VARIANT, {"other_id": 1, **v}),
    "in a list by another link": lambda o, v: writes.update_record(
        o, TEMPLATE, 1, {"used_by_ids": [[0, 0, v]]}
    ),
    "in the list of a new template": lambda o, v: writes.create_record(
        o, TEMPLATE, {"variant_ids": [[0, 0, v]]}
    ),
}
CLEARING = [False, None, [], [[5]], [[5, 0, 0]], [[6, 0, []]], [[6, 0, [3]]], [3], [[5], NEW]]
#: The same name points to a closed model in project 2.
ELSEWHERE = [{"name": "who", "type": "many2one", "comodel": OFF}]


def _with_templates(odoo: FakeBackend, **filled: Any) -> None:
    odoo.names |= {1: "one", 2: "two", 5: "five"}
    one, two = [1, "one"], [2, "two"]
    odoo.rows[PROJECT][2] = {"props_def": ELSEWHERE}
    odoo.rows[TEMPLATE] = {1: {**_task(**filled), "project_id": one}}
    odoo.rows[TEMPLATE][2] = {**_task(), "project_id": two}
    variant = {**_task(**filled), "product_tmpl_id": one, "project_id": one}
    odoo.rows[VARIANT] = {5: variant, 900001: variant}
    odoo.rows[TASK] = {5: {**_task(who=[3, "Known"]), "project_id": one}}
    odoo.rows[TASK][900001] = {**_task(who=[3, "Known"]), "project_id": one}
    odoo.answers["create"] = lambda model, args, kwargs: (
        [900001, 900002] if isinstance(args[0], list) else 900001
    )


async def _refused_when_named(odoo: FakeBackend, name: str, value: Any) -> None:
    """With every right: the list may have entries, and they would be lost
    without a command that says so."""
    before = odoo.access[LINE]
    odoo.access[LINE] = ALL
    for create in NAMED.values():
        with pytest.raises(OdooRefused, match=rf"{name}: .*with update_record"):
            await create(odoo, {name: value})
        assert odoo.changes == []
    odoo.access[LINE] = before


@pytest.mark.asyncio
@pytest.mark.parametrize("value", CLEARING, ids=repr)
async def test_emptying_a_delegated_list_matters_when_the_parent_is_named(
    odoo: FakeBackend, value: Any
) -> None:
    _with_templates(odoo)
    await _refused_when_named(odoo, "line_ids", value)
    for create in NOT_NAMED.values():
        odoo.changes.clear()
        await create(odoo, {"line_ids": value})
        assert len(odoo.changes) == 1


@pytest.mark.asyncio
async def test_other_commands_of_a_delegated_list_need_what_they_do(odoo: FakeBackend) -> None:
    _with_templates(odoo)
    for value in ([NEW], [CHANGE], [[4, 3]], [[2, 3]]):
        for name in ("line_ids", "renamed_ids", "far_ids"):
            await _refused_when_named(odoo, name, value)
    for create in NOT_NAMED.values():
        odoo.changes.clear()
        await create(odoo, {"line_ids": [NEW, CHANGE, [4, 3]]})
        assert len(odoo.changes) == 1
        for command in ([2, 3], [3, 3]):  # these name an entry that exists
            with pytest.raises(OdooAccessDenied, match="'unlink' not allowed"):
                await create(odoo, {"line_ids": [command]})
        assert len(odoo.changes) == 1
    odoo.access[LINE] = ALL - {"write"}  # taking entries over changes them
    for value in ([[6, 0, [3]]], [3], [[4, 3]]):
        with pytest.raises(OdooAccessDenied, match="'write' not allowed"):
            await writes.create_record(odoo, VARIANT, {"line_ids": value})
    await writes.create_record(odoo, VARIANT, {"line_ids": [[6, 0, []]]})


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [{}, {"product_tmpl_id": 1}], ids=repr)
async def test_a_field_that_only_looks_delegated_is_not(
    odoo: FakeBackend, named: dict[str, Any]
) -> None:
    """A required link and the same name also fit an ordinary related field."""
    _with_templates(odoo)
    text = "belongs to the existing" if named else "can belong to an existing"
    for value in [*CLEARING, [NEW], [CHANGE], [[4, 3]]]:
        with pytest.raises(OdooRefused, match=text):
            await writes.create_record(odoo, LOOKALIKE, {**named, "line_ids": value})
    with pytest.raises(OdooRefused, match="Odoo sets it itself"):
        await writes.create_record(odoo, LOOKALIKE, {**named, "code": "x"})
    if not named:
        with pytest.raises(OdooRefused, match=r"cannot be told which product\.template"):
            await writes.create_record(odoo, LOOKALIKE, {"props": {"note": "x"}})
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_the_module_judges_what_is_written_through_a_link(
    odoo: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On this way only the model the call is made on is asked about."""
    _with_templates(odoo)
    event = {**COMMON, "opportunity_id": f("many2one", "crm.lead")}
    price = f("float", related="product_tmpl_id.list_price", store=False)
    lost = f("char", related="gone_id.name", store=False)
    monkeypatch.setitem(FIELDS, "calendar.event", event)
    monkeypatch.setitem(FIELDS, VARIANT, {**FIELDS[VARIANT], "list_price": price, "lost": lost})
    link = f("many2one", TEMPLATE, related="gone_id.tmpl_id")
    monkeypatch.setitem(FIELDS, LINE, {**FIELDS[LINE], "tmpl_id": link})
    odoo.access["calendar.event"] = KEEP
    del odoo.access[TEMPLATE]
    values = {"list_price": 5.0, "lost": "x"}
    await writes.create_record(odoo, VARIANT, values)
    await writes.update_record(odoo, VARIANT, 5, values)
    await writes.create_record(odoo, "calendar.event", {"opportunity_id": 1})
    sent = [args[-1] for _, _, args, _ in odoo.changes]
    assert sent == [values, values, {"opportunity_id": 1}]
    assert TEMPLATE not in {model for model, _ in odoo.checked}
    listed = await reads.get_fields(odoo, VARIANT, ["list_price", "lost"])
    assert [row["readonly"] for row in listed["fields"]] == [False, False]
    named = await reads.get_fields(odoo, "calendar.event", ["opportunity_id"])
    assert named["note"] is None
    odoo.access[TEMPLATE] = KEEP
    await writes.update_record(odoo, TEMPLATE, 5, {"line_ids": [[0, 0, {"name": "x"}]]})
    assert len(odoo.changes) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("related", ["product_tmpl_id.x_id.line_ids", "other_id.line_ids"])
async def test_the_path_has_to_match_the_delegation_as_well(
    odoo: FakeBackend, monkeypatch: pytest.MonkeyPatch, related: str
) -> None:
    changed = {**FIELDS[VARIANT], "line_ids": f("one2many", LINE, related=related, store=False)}
    monkeypatch.setitem(FIELDS, VARIANT, changed)
    with pytest.raises(OdooRefused, match="line_ids: this list can belong to an existing"):
        await writes.create_record(odoo, VARIANT, {"line_ids": [NEW]})
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMED)
async def test_properties_of_a_named_parent_are_not_emptied_by_a_create(
    odoo: FakeBackend, name: str
) -> None:
    create = NAMED[name]
    _with_templates(odoo, note="a", closed=[9, "Secret"])
    given: dict[str, Any]
    for given in ({}, {"note": "b"}):
        with pytest.raises(
            OdooRefused, match=r"would empty .*'closed'.*product\.template"
        ) as error:
            await create(odoo, {"props": given})
        assert "Secret" not in str(error.value)
    with pytest.raises(OdooAccessDenied, match="closed would link to"):
        await create(odoo, {"props": {"note": "b", "closed": 10}})
    assert odoo.changes == []
    # With two templates in question the link has to be there in both.
    full = {"note": "b", "closed": False if name == "in the list, naming another" else 9}
    await create(odoo, {"props": full})
    assert len(odoo.changes) == 1
    odoo.changes.clear()
    for missing in ("write", "read"):
        odoo.access[TEMPLATE] = ALL - {missing}
        with pytest.raises(OdooAccessDenied, match=f"'{missing}' not allowed on model '{TEMPLATE}"):
            await create(odoo, {"props": full})
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NOT_NAMED)
async def test_properties_of_a_new_parent_have_nothing_to_lose(
    odoo: FakeBackend, name: str
) -> None:
    _with_templates(odoo, note="a")
    time = "2026-01-15T12:00:00Z"
    await NOT_NAMED[name](odoo, {"props": {"tags": ["t"], "when": time}})
    ((_, _, args, _),) = odoo.changes
    assert '"when": "2026-01-15 12:00:00"' in json.dumps(args)


@pytest.mark.asyncio
async def test_a_parent_whose_values_cannot_be_read_stops_the_create(odoo: FakeBackend) -> None:
    _with_templates(odoo)
    note = {"props": {"note": "x"}}
    with pytest.raises(OdooRefused, match=r"Record\(s\) not found: product\.template .* \[77\]"):
        await writes.create_record(odoo, VARIANT, {"product_tmpl_id": 77, **note})
    # Whose list this is, and by which link, is not told for a related one.
    with pytest.raises(OdooRefused, match=r"cannot be told which product\.template"):
        await writes.update_record(odoo, VARIANT, 900001, {"variant_ids": [[0, 0, note]]})
    with pytest.raises(OdooRefused, match=r"line_ids: .*with update_record"):
        nested = {"variant_ids": [[0, 0, {"line_ids": []}]]}
        await writes.update_record(odoo, VARIANT, 900001, nested)
    for answer in (OdooUnreachable(), [{"id": 1}]):
        odoo.answers["read"] = answer
        with pytest.raises(OdooUnreachable):
            await writes.create_record(odoo, VARIANT, {"product_tmpl_id": 1, **note})
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_every_parent_in_question_counts(
    odoo: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_templates(odoo)
    note = {"props": {"note": "x"}}
    # The list says template 1, the values say 2, and only that has a value.
    odoo.rows[TEMPLATE][2] = _task(closed=[9, "Secret"])
    nested = {"variant_ids": [[0, 0, {"product_tmpl_id": 2, **note}]]}
    with pytest.raises(OdooRefused, match=r"'closed'.* of product\.template record 2\."):
        await writes.update_record(odoo, TEMPLATE, 1, nested)
    # Siblings of a variant that is new, with a new template, are new as well.
    await writes.create_record(odoo, VARIANT, {"variant_ids": [[0, 0, note]]})
    assert len(odoo.changes) == 1
    # The link of a related list is known, but it belongs to another record;
    # that of the other list is not known.
    siblings = {**FIELDS[VARIANT]["variant_ids"], "relation_field": "product_tmpl_id"}
    loose = f("one2many", VARIANT)
    monkeypatch.setitem(
        FIELDS, VARIANT, {**FIELDS[VARIANT], "variant_ids": siblings, "loose_ids": loose}
    )
    fresh = FakeBackend()  # field lists are remembered
    _with_templates(fresh)
    for name in ("variant_ids", "loose_ids"):
        with pytest.raises(OdooRefused, match=r"cannot be told which product\.template"):
            await writes.update_record(fresh, VARIANT, 5, {name: [[0, 0, note]]})
    assert fresh.changes == []


@pytest.mark.asyncio
async def test_parents_are_read_in_one_request(odoo: FakeBackend) -> None:
    _with_templates(odoo)
    records = [{"product_tmpl_id": i, "props": {"note": "x"}} for i in (1, 2, 1)]
    odoo.answers["create"] = [900001, 900002, 900003]
    await writes.create_records(odoo, VARIANT, records)
    reads = [args for model, method, args, _ in odoo.calls if (model, method) == (TEMPLATE, "read")]
    assert reads == [[[1, 2], ["props"]]]


WHO = {"who": 3}
#: Changes that move a record, or its template, while its properties are set.
MOVES: dict[str, Callable[[FakeBackend], Any]] = {
    "update_record": lambda o: writes.update_record(
        o, TASK, 900001, {"project_id": 2, "props": WHO}
    ),
    "to none": lambda o: writes.update_record(o, TASK, 900001, {"props": WHO, "project_id": False}),
    "same values for several": lambda o: writes.update_records(
        o, TASK, [900001, 5], {"project_id": 2, "props": WHO}
    ),
    "each its own": lambda o: writes.update_records(
        o,
        TASK,
        updates=[
            {"id": 5, "values": {"name": "x"}},
            {"id": 900001, "values": {"project_id": 2, "props": WHO}},
        ],
    ),
    "nested": lambda o: writes.update_record(
        o, PROJECT, 900001, {"seen_ids": [[1, 5, {"project_id": 2, "props": WHO}]]}
    ),
    "in two commands": lambda o: writes.update_record(
        o, PROJECT, 900001, {"seen_ids": [[1, 5, {"project_id": 2}], [1, 5, {"props": WHO}]]}
    ),
    "added to a list": lambda o: writes.update_record(
        o, PROJECT, 2, {"task_ids": [[4, 5], [1, 5, {"props": WHO}]]}
    ),
    "added to a list of unknown link": lambda o: writes.update_record(
        o, PROJECT, 1, {"seen_ids": [[4, 5], [1, 5, {"props": WHO}]]}
    ),
    "added to two lists": lambda o: writes.update_records(
        o, PROJECT, [1, 2], {"task_ids": [[4, 5], [1, 5, {"props": WHO}]]}
    ),
    "added to a new one": lambda o: writes.create_record(
        o, PROJECT, {"task_ids": [[4, 5], [1, 5, {"props": WHO}]]}
    ),
    "to another template": lambda o: writes.update_record(
        o, VARIANT, 5, {"product_tmpl_id": 2, "props": WHO}
    ),
    "with its template": lambda o: writes.update_record(
        o, VARIANT, 5, {"project_id": 2, "props": WHO}
    ),
    "by its template": lambda o: writes.update_record(
        o, TEMPLATE, 1, {"project_id": 2, "variant_ids": [[1, 5, {"props": WHO}]]}
    ),
    "by a variant": lambda o: writes.update_record(
        o, TEMPLATE, 1, {"props": WHO, "variant_ids": [[1, 5, {"project_id": 2}]]}
    ),
    "by another variant": lambda o: writes.update_record(
        o,
        TEMPLATE,
        1,
        {"variant_ids": [[1, 5, {"project_id": 2}], [1, 900001, {"props": WHO}]]},
    ),
    "by a new variant of an unknown template": lambda o: writes.update_record(
        o, VARIANT, 5, {"variant_ids": [[0, 0, {"project_id": 2}], [1, 900001, {"props": WHO}]]}
    ),
    "by a new variant": lambda o: writes.create_record(
        o, VARIANT, {"product_tmpl_id": 1, "project_id": 2, "props": WHO}
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", MOVES)
async def test_properties_are_not_set_while_their_definition_changes(
    odoo: FakeBackend, name: str
) -> None:
    _with_templates(odoo, who=[3, "Known"])
    with pytest.raises(OdooRefused, match=r"props: .* first, then set the properties"):
        await MOVES[name](odoo)
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_parent_that_stays_the_same_can_be_passed_along(odoo: FakeBackend) -> None:
    _with_templates(odoo, who=[3, "Known"])
    values = {"project_id": 1, "props": WHO}
    await writes.update_record(odoo, TASK, 900001, values)
    await writes.update_records(odoo, TASK, [5, 900001], values)
    await writes.update_record(odoo, PROJECT, 1, {"task_ids": [[4, 5], [1, 5, {"props": WHO}]]})
    await writes.update_record(odoo, VARIANT, 5, {**values, "product_tmpl_id": 1})
    await writes.create_record(odoo, VARIANT, {**values, "product_tmpl_id": 1})
    # Moving another record is no concern of this one.
    other = [[1, 5, {"project_id": 2}], [1, 900001, {"props": WHO}]]
    await writes.update_record(odoo, PROJECT, 1, {"seen_ids": other})
    # Nor is a link that defines nothing.
    await writes.update_record(odoo, VARIANT, 5, {"other_id": 2, "props": WHO})
    odoo.rows[TASK][5]["project_id"] = False
    for none in (False, None):
        await writes.update_record(odoo, TASK, 5, {"project_id": none, "props": WHO})
    assert len(odoo.changes) == 9


@pytest.mark.asyncio
async def test_a_create_is_checked_against_the_definition_of_the_named_parent(
    odoo: FakeBackend,
) -> None:
    _with_templates(odoo)
    link = {"props": {"who": 3}}
    await writes.create_record(odoo, TASK, {"project_id": 1, **link})
    await writes.update_record(odoo, PROJECT, 1, {"task_ids": [[0, 0, link]]})
    await writes.create_record(odoo, VARIANT, {"project_id": 1, **link})
    assert len(odoo.changes) == 3
    for model, record in ((TASK, {"project_id": 2, **link}), (TASK, link), (VARIANT, link)):
        with pytest.raises(OdooAccessDenied, match="who would link to"):
            await writes.create_record(odoo, model, record)
    with pytest.raises(OdooAccessDenied, match="who would link to"):
        await writes.update_record(odoo, PROJECT, 2, {"task_ids": [[0, 0, link]]})
    # Known in project 1 only.
    with pytest.raises(OdooRefused, match=r"'note'.* does not exist"):
        await writes.create_record(odoo, TASK, {"project_id": 2, "props": {"note": "x"}})
    with pytest.raises(OdooRefused, match=r"not found: project\.project .* \[77\]"):
        await writes.create_record(odoo, TASK, {"project_id": 77, **link})
    assert len(odoo.changes) == 3


@pytest.mark.asyncio
async def test_a_delegated_field_is_judged_by_its_original(odoo: FakeBackend) -> None:
    """`code` is stored at the template, and a write to the variant gets there."""
    ways = _ways(odoo, VARIANT)
    await _sent_everywhere(odoo, ways, {"code": "x"}, {"code": "x"})
    odoo.changes.clear()
    for name in ("stock", "other_code"):
        await _refused_everywhere(odoo, ways, {name: 5}, f"Field '{name}' on {VARIANT} cannot")
    # Without a look at the template it is not known.
    odoo.access[TEMPLATE] = frozenset({"write"})
    await _refused_everywhere(odoo, ways, {"code": "x"}, "Field 'code' on .* cannot be set")


@pytest.mark.asyncio
async def test_a_property_definition_cannot_be_written(odoo: FakeBackend) -> None:
    for value in ([], False, DEFINITIONS):
        await _refused_everywhere(
            odoo, _ways(odoo, PROJECT), {"props_def": value}, r"props_def.*defines properties"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, None])
async def test_an_empty_list_on_a_new_variant_empties_the_one_of_its_template(
    odoo: FakeBackend, empty: Any
) -> None:
    new = _ways(odoo, VARIANT)[:2]
    values = {"product_tmpl_id": 1, "line_ids": empty}
    text = r"line_ids: .*product\.template record.*with update_record"
    await _refused_everywhere(odoo, new, values, text)
    nested = [[0, 0, {"line_ids": empty}]]
    FIELDS_WITH_VARIANTS = {**FIELDS[ORDER], "variant_ids": f("one2many", VARIANT)}
    odoo.answers["fields_get"] = lambda model, args, kwargs: (
        FIELDS_WITH_VARIANTS if model == ORDER else FIELDS[model]
    )
    with pytest.raises(OdooRefused, match=text):
        await writes.update_record(odoo, ORDER, 900001, {"variant_ids": nested})
    assert odoo.changes == []
    # A list of the variant itself, and links that are only links, are as before.
    await _sent_everywhere(odoo, new, {"own_ids": empty}, {"own_ids": empty})
    await _sent_everywhere(odoo, new, {"tag_ids": empty}, {"tag_ids": empty})


LINKS_TO_FILE: dict[str, Callable[[int], dict[str, Any]]] = {
    "many2one": lambda i: {"file_id": i},
    "add": lambda i: {"file_ids": [[4, i, 0]]},
    "replace": lambda i: {"file_ids": [[6, 0, [5, i]]]},
    "ids": lambda i: {"file_ids": [5, i]},
    "add to one2many": lambda i: {"own_file_ids": [[4, i]]},
    "reference": lambda i: {"ref": f"ir.attachment,{i}"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("link", LINKS_TO_FILE.values(), ids=LINKS_TO_FILE)
async def test_a_file_of_a_closed_model_cannot_be_linked(
    odoo: FakeBackend, link: Callable[[int], dict[str, Any]]
) -> None:
    ways = _ways(odoo, DOCUMENT, "child_ids")
    await _refused_everywhere(odoo, ways, link(7), r"attachment 7 belongs to 'x\.off'")
    await _refused_everywhere(odoo, ways, link(99), r"ir\.attachment with ID\(s\) \[99\]")
    await _sent_everywhere(odoo, ways, link(6), link(6))
    odoo.changes.clear()
    odoo.access[ATTACHMENT] = frozenset({"write", "create"})
    with pytest.raises(OdooAccessDenied, match="Operation 'read' not allowed"):
        await ways[0](link(6))
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["ir.attachment,+7", " ir.attachment , 7", "ir.attachment"])
async def test_an_unclear_reference_to_a_file_is_refused(odoo: FakeBackend, value: str) -> None:
    await _refused_everywhere(odoo, _ways(odoo, DOCUMENT), {"ref": value}, "Invalid value for")
    await _sent_everywhere(odoo, _ways(odoo, DOCUMENT), {"ref": "x.off,7"}, {"ref": "x.off,7"})


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [OFF, "x.unknown", 5, True, ["res.partner"]])
async def test_a_file_cannot_be_given_to_a_closed_model(odoo: FakeBackend, owner: Any) -> None:
    odoo.names[6] = "file"
    nested = [
        lambda v: writes.create_record(odoo, DOCUMENT, {"file_ids": [[0, 0, v]]}),
        lambda v: writes.update_record(odoo, DOCUMENT, 900001, {"file_ids": [[1, 6, v]]}),
    ]
    values = {"res_model": owner, "res_id": 1}
    await _refused_everywhere(
        odoo, [*_ways(odoo, ATTACHMENT)[:2], *nested], values, "not accessible|res_model"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"res_model": PARTNER, "res_id": 900001},
        {"res_id": 5},
        {"res_model": False},
        {"res_field": "ref"},
        {"public": True},
        {"access_token": "known"},
        {"name": "only the name"},
    ],
    ids=repr,
)
async def test_a_file_cannot_be_taken_from_a_closed_model(
    odoo: FakeBackend, values: dict[str, Any]
) -> None:
    odoo.names |= {6: "open", 7: "closed"}
    ways: list[Callable[[int], Any]] = [
        lambda i: writes.update_record(odoo, ATTACHMENT, i, values),
        lambda i: writes.update_records(odoo, ATTACHMENT, [6, i], values),
        lambda i: writes.update_records(odoo, ATTACHMENT, updates=[{"id": i, "values": values}]),
        lambda i: writes.update_record(odoo, DOCUMENT, 900001, {"file_ids": [[1, i, values]]}),
    ]
    for way in ways:
        with pytest.raises(OdooAccessDenied, match=r"attachment 7 belongs to 'x\.off'"):
            await way(7)
    assert odoo.changes == []
    for way in ways:
        await way(6)
    assert len(odoo.changes) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["id", "parent_path", "write_date", "amount", "display_name"])
async def test_a_field_odoo_would_ignore_is_refused(odoo: FakeBackend, name: str) -> None:
    text = f"Field '{name}' on sale.order cannot be set"
    await _refused_everywhere(odoo, _ways(odoo, ORDER), {"name": "x", name: 5}, text)


@pytest.mark.asyncio
async def test_a_field_odoo_would_ignore_is_refused_in_nested_values(odoo: FakeBackend) -> None:
    for name in ("id", "write_date", "total"):
        for command in ([0, 0, {name: 5}], [1, 3, {name: 5}]):
            with pytest.raises(OdooRefused, match=f"Field '{name}' on {LINE} cannot be set"):
                await writes.update_record(odoo, ORDER, 900001, {"order_line": [command]})
    assert odoo.changes == []
    # Read-only in Odoo's forms only: it is stored, so a write reaches it.
    await writes.update_record(odoo, ORDER, 900001, {"state": "sale"})
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ("2026-01-15T12:00:00+00:00", "2026-01-15 12:00:00"),
        ("2026-01-15T12:00:00Z", "2026-01-15 12:00:00"),
        ("2026-01-15T12:00:00z", "2026-01-15 12:00:00"),
        ("2026-01-15 12:00:00+02:00", "2026-01-15 10:00:00"),
        ("2026-01-15T00:30:00.250+0530", "2026-01-14 19:00:00"),
        ("2026-01-15T12:00-05", "2026-01-15 17:00:00"),
        # Odoo's to judge, as today.
        *((v, v) for v in ("2026-01-15 12:00:00", "2026-01-15T12:00:00", "2026-01-15")),
        *((v, v) for v in ("nonsense", "2026-13-15T12:00:00Z", "0001-01-01T00:00:00+02:00")),
        *((v, v) for v in (False, None, 5, "")),
    ],
)
async def test_a_time_as_our_read_tools_give_it_can_be_written(
    odoo: FakeBackend, given: Any, sent: Any
) -> None:
    ways = _ways(odoo, ORDER)
    await _sent_everywhere(odoo, ways, {"date_order": given}, {"date_order": sent})
    for code, target in ((0, 0), (1, 3)):
        values = {"order_line": [[code, target, {"name": given, "start": given}]]}
        kept = {"order_line": [[code, target, {"name": given, "start": sent}]]}
        await _sent_everywhere(odoo, ways, values, kept)
        assert values["order_line"][0][2]["start"] == given  # the caller's own stays
    for name in ("name", "day"):  # no datetime fields
        await _sent_everywhere(odoo, ways, {name: given}, {name: given})


# ---- messages ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_note_reaches_colleagues_only(odoo: FakeBackend) -> None:
    """Odoo mails everyone who is named, also for an internal note."""
    assert (await _posted(odoo, "x", partner_ids=[3]))["partner_ids"] == [3]
    assert (await _posted(odoo, "x", partner_ids=[3, 4], subtype="comment"))["partner_ids"] == [
        3,
        4,
    ]
    odoo.changes.clear()
    odoo.rows[PARTNER][8] = {"partner_share": None}
    for ids in ([4], [3, 4], [8]):
        for message_type in ("comment", "notification"):
            with pytest.raises(OdooRefused, match=rf"\[{ids[-1]}\].*subtype=\"comment\""):
                await writes.post_message(
                    odoo, PARTNER, 900001, "x", partner_ids=ids, message_type=message_type
                )
    for subtype in ("note", "comment"):
        with pytest.raises(OdooRefused, match=r"res\.partner with ID\(s\) \[77\]"):
            await writes.post_message(
                odoo, PARTNER, 900001, "x", partner_ids=[3, 77], subtype=subtype
            )
    odoo.access[PARTNER] = frozenset({"write"})
    odoo.access[ORDER] = KEEP
    for subtype in ("note", "comment"):
        with pytest.raises(OdooAccessDenied, match=r"'read' not allowed on model 'res\.partner'"):
            await writes.post_message(odoo, ORDER, 900001, "x", partner_ids=[3], subtype=subtype)
    assert odoo.changes == []


async def _posted(odoo: FakeBackend, body: str, **more: Any) -> dict[str, Any]:
    odoo.answers["message_post"] = 930001
    odoo.changes.clear()
    await writes.post_message(odoo, PARTNER, 900001, body, **more)
    ((model, method, args, message),) = odoo.changes
    assert (model, method, args) == (PARTNER, "message_post", [900001])
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "sent"),
    [
        ("one", "<p>one</p>"),
        ("one\ntwo\r\nthree\rfour", "<p>one<br>two<br>three<br>four</p>"),
        ("one\n\ntwo", "<p>one<br><br>two</p>"),
        ("a < b && c > d", "<p>a &lt; b &amp;&amp; c &gt; d</p>"),
        ("&lt;b&gt; &nbsp;", "<p>&amp;lt;b&amp;gt; &amp;nbsp;</p>"),
        ("</p><script>alert(1)</script>", "<p>&lt;/p&gt;&lt;script&gt;alert(1)&lt;/script&gt;</p>"),
        ('<img src=x onerror="a()">', '<p>&lt;img src=x onerror="a()"&gt;</p>'),
        ("<br>", "<p>&lt;br&gt;</p>"),
    ],
)
async def test_post_message_escapes_plain_text(odoo: FakeBackend, body: str, sent: str) -> None:
    message = await _posted(odoo, body)
    assert message["body"] == sent
    assert message["body_is_html"] is True  # else Odoo shows our own tags as text


@pytest.mark.asyncio
async def test_every_argument_of_a_message_reaches_odoo(odoo: FakeBackend) -> None:
    assert await _posted(
        odoo,
        "<b>x</b>",
        body_is_html=True,
        subtype="comment",
        message_type="notification",
        partner_ids=[3],
        attachment_ids=[5],
        subject="s",
    ) == {
        "body": "<b>x</b>",
        "body_is_html": True,
        "subtype_xmlid": "mail.mt_comment",
        "message_type": "notification",
        "partner_ids": [3],
        "attachment_ids": [5],
        "subject": "s",
    }
    plain = await _posted(odoo, "x", partner_ids=[], attachment_ids=[], subject=None)
    assert plain.keys() == {"body", "body_is_html", "subtype_xmlid", "message_type"}
    assert plain["subtype_xmlid"] == "mail.mt_note"


@pytest.mark.asyncio
async def test_a_file_of_a_closed_model_is_not_attached(odoo: FakeBackend) -> None:
    """Everyone who can read the message could open it."""
    await _posted(odoo, "x", attachment_ids=[5, 6])
    odoo.changes.clear()
    for ids, message in (([5, 7], "x.off"), ([5, 8], r"ir.attachment with ID\(s\) \[8\]")):
        with pytest.raises(OdooRefused, match=message):
            await writes.post_message(odoo, PARTNER, 900001, "x", attachment_ids=ids)
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_a_model_without_messages_is_told_from_a_forbidden_one(odoo: FakeBackend) -> None:
    denied = OdooMethodDenied("Access denied by MCP for model 'x' method 'message_post'.")
    odoo.answers["message_post"] = denied
    with pytest.raises(OdooRefused, match="does not support chatter"):
        await writes.post_message(odoo, TAG, 910001, "x")
    with pytest.raises(OdooMethodDenied):
        await writes.post_message(odoo, PARTNER, 900001, "x")
    assert len(odoo.changes) == 2


# ---- what became of a write --------------------------------------------------

EVERY_WRITE: dict[str, tuple[str, dict[str, Any]]] = {
    "create_record": ("create", {"values": ONE}),
    "create_records": ("create", {"records": [ONE, ONE]}),
    "update_record": ("write", {"record_id": 900001, "values": ONE}),
    "update_records": ("write", {"record_ids": [900001, 900003], "values": ONE}),
    "delete_record": ("unlink", {"record_id": 900001}),
    "post_message": ("message_post", {"record_id": 900001, "body": "x"}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", EVERY_WRITE)
async def test_unknown_outcome_tells_the_agent_to_check_first(odoo: FakeBackend, tool: str) -> None:
    odoo.access[PARTNER] = ALL
    method, arguments = EVERY_WRITE[tool]
    odoo.answers[method] = WriteOutcomeUnknown()
    with pytest.raises(WriteOutcomeUnknown) as caught:
        await getattr(writes, tool)(odoo, PARTNER, **arguments)
    text = str(caught.value)
    assert "may or may not have been carried out" in text
    assert "Do not repeat it" in text
    assert "read the records in Odoo" in text
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OdooRefused("Odoo error: no"), OdooRateLimited()])
@pytest.mark.parametrize("tool", EVERY_WRITE)
async def test_no_error_makes_a_tool_write_again(
    odoo: FakeBackend, tool: str, error: OdooError
) -> None:
    odoo.access[PARTNER] = ALL
    method, arguments = EVERY_WRITE[tool]
    odoo.answers[method] = error
    with pytest.raises(type(error)):
        await getattr(writes, tool)(odoo, PARTNER, **arguments)
    assert len(odoo.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, True, False, 0, "5", [], [5, 6, 7], [5, None], {}])
async def test_an_answer_without_the_new_ids_leaves_the_outcome_open(
    odoo: FakeBackend, answer: Any
) -> None:
    """The records may well exist, so it must not read like a failure."""
    odoo.answers |= {"create": answer, "message_post": answer}
    for tool in ("create_record", "create_records", "post_message"):
        with pytest.raises(WriteOutcomeUnknown):
            await getattr(writes, tool)(odoo, PARTNER, **EVERY_WRITE[tool][1])


async def _never(*_: Any) -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        OdooRefused("Odoo error: no"),
        OdooLoginRefused(),
        OdooUnreachable(),
        OdooRateLimited(),
        [],
        "nonsense",
        _never,
    ],
    ids=["refused", "login", "unreachable", "rate limit", "gone", "unreadable", "silent"],
)
async def test_a_confirmed_write_stays_done_when_the_names_cannot_be_read(
    odoo: FakeBackend, answer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(writes, "NAMES_SECONDS", 0.05)
    odoo.answers["read"] = answer
    each = {"updates": [{"id": 900001, "values": ONE}]}
    runs = [(tool, EVERY_WRITE[tool][1]) for tool in list(EVERY_WRITE)[:4]]
    for tool, arguments in [*runs, ("update_records", each)]:
        odoo.answers["create"] = [900001, 900003] if tool == "create_records" else 900001
        odoo.changes.clear()
        result = await getattr(writes, tool)(odoo, PARTNER, **arguments)
        assert result["success"] is True
        assert "was carried out" in result["note"]
        assert "do not repeat" in result["note"]
        assert result["message"].startswith("Successfully")
        first = result["record"] if "record" in result else result["records"][0]
        assert first["id"] == 900001
        assert "display_name" not in first
        assert len(odoo.changes) == 1


@pytest.mark.asyncio
async def test_a_model_closed_for_reading_can_still_be_created(odoo: FakeBackend) -> None:
    odoo.access[PARTNER] = frozenset({"create"})
    odoo.answers["create"] = 900001
    result = await writes.create_record(odoo, PARTNER, ONE)
    assert result["success"] is True
    assert result["record"] == {"id": 900001}
    assert [method for _, method, _, _ in odoo.calls] == ["fields_get", "create"]


FOUR = [900001, 900002, 900003, 900004]


def _fails_at(record_id: int, error: OdooError) -> Callable[..., Any]:
    return lambda model, args, kwargs: error if args[0] == [record_id] else True


@pytest.mark.asyncio
@pytest.mark.parametrize("at", range(4))
@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (OdooRefused("Odoo error: no"), "not_changed"),
        (OdooAccessDenied(), "not_changed"),
        (OdooLoginRefused(), "not_changed"),
        (OdooRateLimited(7), "not_changed"),
        (OdooUnreachable(), "not_changed"),
        (WriteOutcomeUnknown(), "unknown"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
async def test_updates_stop_at_the_first_failure_and_say_what_was_done(
    odoo: FakeBackend, error: OdooError, outcome: str, at: int
) -> None:
    odoo.answers["write"] = _fails_at(FOUR[at], error)
    updates = [{"id": i, "values": {"ref": str(i)}} for i in FOUR]
    running = writes.update_records(odoo, PARTNER, updates=updates)
    if at == 0 and isinstance(error, OdooRateLimited):
        with pytest.raises(OdooRateLimited):  # nothing to report but this
            await running
        return
    result = await running
    assert odoo.changes == [(PARTNER, "write", [[i], {"ref": str(i)}], {}) for i in FOUR[: at + 1]]
    assert next(iter(result)) == "message"
    message = result.pop("message")
    reason = str(error)
    if isinstance(error, OdooRateLimited):
        reason = "Odoo asked for a pause of 7 s, so this change was not carried out"
    assert result == {
        "success": False,
        "updated_count": at,
        "records": [{"id": i} for i in FOUR[:at]],
        "failed": {"id": FOUR[at], "outcome": outcome, "reason": reason},
        "not_tried": FOUR[at + 1 :],
    }
    assert f"Only {at} of 4 res.partner records were updated." in message
    assert f"Updated: {', '.join(map(str, FOUR[:at])) or 'none'}." in message
    known = "Not updated" if outcome == "not_changed" else "Unknown whether updated"
    assert f"{known}: {FOUR[at]}." in message
    assert reason.rstrip(".") in message
    assert message.index("Not tried:") < message.index(reason.rstrip("."))
    assert f"Not tried: {', '.join(map(str, FOUR[at + 1 :])) or 'none'}." in message


@pytest.mark.asyncio
async def test_updates_are_written_in_the_order_given(odoo: FakeBackend) -> None:
    order = [900003, 900001, 900004]
    updates = [{"id": i, "values": ONE} for i in order]
    result = await writes.update_records(odoo, PARTNER, updates=updates)
    assert [args[0] for _, _, args, _ in odoo.changes] == [[i] for i in order]
    assert [record["id"] for record in result["records"]] == order


@pytest.mark.asyncio
async def test_a_long_series_ends_before_the_caller_gives_up(
    odoo: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]
    monkeypatch.setattr(writes, "_now", lambda: clock[0])

    def write(*_: Any) -> bool:
        clock[0] += 30
        return True

    odoo.answers["write"] = write
    updates = [{"id": i, "values": ONE} for i in FOUR]
    result = await writes.update_records(odoo, PARTNER, updates=updates)
    assert (result["success"], result["updated_count"]) == (False, 2)
    assert (result["failed"], result["not_tried"]) == (None, FOUR[2:])
    assert "Stopped after 45 s" in result["message"]
    assert len(odoo.changes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", EVERY_WRITE)
async def test_a_write_is_not_started_when_the_checks_took_too_long(
    odoo: FakeBackend, tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """120 s for the write on top would end after the core has given up."""
    odoo.access[PARTNER] = ALL
    clock = [0.0]
    monkeypatch.setattr(writes, "_now", lambda: clock[0])
    allowed = odoo.check_access

    async def slow(model: str, operation: str) -> None:
        clock[0] = 46
        await allowed(model, operation)

    odoo.check_access = slow  # type: ignore[method-assign]
    with pytest.raises(OdooNotStarted, match="Nothing was changed"):
        await getattr(writes, tool)(odoo, PARTNER, **EVERY_WRITE[tool][1])
    assert odoo.changes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [False, None, 0, 1, "yes", []])
async def test_only_a_clear_yes_confirms_a_change(odoo: FakeBackend, answer: Any) -> None:
    odoo.access[PARTNER] = ALL
    odoo.answers |= {"write": answer, "unlink": answer}
    for tool in ("update_record", "update_records", "delete_record"):
        with pytest.raises(WriteOutcomeUnknown):
            await getattr(writes, tool)(odoo, PARTNER, **EVERY_WRITE[tool][1])
    updates = [{"id": i, "values": ONE} for i in FOUR]
    result = await writes.update_records(odoo, PARTNER, updates=updates)
    assert (result["success"], result["updated_count"]) == (False, 0)
    assert (result["failed"]["id"], result["failed"]["outcome"]) == (FOUR[0], "unknown")
    assert len(odoo.changes) == 4


@pytest.mark.asyncio
async def test_a_rate_limit_in_a_series_does_not_deny_what_was_done(odoo: FakeBackend) -> None:
    odoo.answers["write"] = _fails_at(FOUR[2], OdooRateLimited(7))
    updates = [{"id": i, "values": ONE} for i in FOUR]
    result = await writes.update_records(odoo, PARTNER, updates=updates)
    for text in (result["message"], result["failed"]["reason"]):
        assert "nothing was" not in text.lower()
        assert "rate limit" not in text  # oc8 would keep only that
        assert "asked for a pause of 7 s" in text


# ---- over real sockets -------------------------------------------------------


@pytest_asyncio.fixture
async def server() -> AsyncIterator[FakeOdoo]:
    fake = FakeOdoo()
    await fake.start()
    yield fake
    await fake.stop()


@pytest_asyncio.fixture
async def connected(server: FakeOdoo) -> AsyncIterator[Any]:
    settings = {
        "ODOO_URL": server.url,
        "ODOO_DB": DB,
        "ODOO_USER": LOGIN,
        "ODOO_PASSWORD": KEY,
        "ODOO_API_KEY": KEY,
    }
    backend = module_backend.ModuleBackend(config.from_env(settings))
    yield backend
    await backend.aclose()


class Database:
    """What Odoo has stored: every write that was really carried out. The
    connection breaks right after write number `drop_after`."""

    def __init__(self, server: FakeOdoo, drop_after: int = 0) -> None:
        self.done: list[tuple[str, Any]] = []
        self.arrived = 0
        self._drop_after = drop_after
        server.execute = self.execute

    def execute(self, request: Request) -> Reply:
        _, _, _, model, method, args, _ = request.rpc
        if method == "fields_get":
            return rpc(FIELDS[model])
        if method == "search":
            return rpc(args[0][0][2])
        if method == "read":
            return rpc([{"id": i, "display_name": f"n{i}"} for i in args[0]])
        self.arrived += 1
        self.done.append((method, args))
        if self.arrived == self._drop_after:
            raise Drop
        if method != "create":
            return rpc(True)
        return rpc([11, 12] if isinstance(args[0], list) else 11)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["create_record", "create_records", "update_record"])
async def test_a_connection_lost_after_the_write_leaves_exactly_one(
    server: FakeOdoo, connected: Any, tool: str
) -> None:
    database = Database(server, drop_after=1)
    method, arguments = EVERY_WRITE[tool]
    text = await _run(connected, tool, {"model": PARTNER, **arguments})
    assert text == f"Error executing tool {tool}: {WriteOutcomeUnknown.default_message}"
    await asyncio.sleep(0.05)  # a repeat would arrive now
    assert [name for name, _ in database.done] == [method]


@pytest.mark.asyncio
async def test_a_connection_lost_in_the_middle_of_updates_stops_them(
    server: FakeOdoo, connected: Any
) -> None:
    database = Database(server, drop_after=2)
    updates = [{"id": i, "values": {"ref": str(i)}} for i in (1, 2, 3)]
    result = await _run(connected, "update_records", {"model": PARTNER, "updates": updates})
    await asyncio.sleep(0.05)
    assert database.done == [("write", [[1], {"ref": "1"}]), ("write", [[2], {"ref": "2"}])]
    assert result["success"] is False
    assert result["records"] == [{"id": 1}]
    assert (result["failed"]["id"], result["failed"]["outcome"]) == (2, "unknown")
    assert result["not_tried"] == [3]
    assert "read the records in Odoo" in result["message"]


@pytest.mark.asyncio
async def test_a_lost_read_after_the_write_is_no_error(server: FakeOdoo, connected: Any) -> None:
    database = Database(server)

    def execute(request: Request) -> Reply:
        if request.rpc[4] == "read":
            raise Drop
        return database.execute(request)

    server.execute = execute
    result = await _run(connected, "create_record", {"model": PARTNER, "values": ONE})
    assert (result["success"], result["record"]) == (True, {"id": 11})
    assert "do not repeat" in result["note"]
    assert result["url"] == f"{server.url}/odoo/res.partner/11"
    assert len(database.done) == 1


@pytest.mark.asyncio
async def test_updates_that_cannot_be_sent_are_found_before_the_first(
    server: FakeOdoo, connected: Any
) -> None:
    database = Database(server)
    updates = [{"id": 1, "values": ONE}, {"id": 2, "values": {"ref": "a\x00b"}}]
    text = await _run(connected, "update_records", {"model": PARTNER, "updates": updates})
    assert "control characters" in text
    assert database.done == []


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["one write", "a series"])
async def test_waiting_for_a_free_slot_counts(
    server: FakeOdoo, connected: Any, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    """All slots are taken once the checks are done, and stay so."""
    monkeypatch.setattr(writes, "SERIES_SECONDS", 0.5)
    database = Database(server)
    blocked = asyncio.Event()

    async def execute(request: Request) -> Reply:
        if request.rpc[4] == "search_count":
            await blocked.wait()
        return database.execute(request)

    server.execute = execute
    real = connected.call
    others: list[asyncio.Task[Any]] = []

    async def call(model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "write" and not others:
            for _ in range(transport.MAX_REQUESTS):
                work = real(PARTNER, "search_count", [[]], {}, write=False)
                others.append(asyncio.create_task(work))
            await asyncio.sleep(0.1)
        return await real(model, method, *args, **kwargs)

    connected.call = call
    given = {
        "one write": {"record_ids": [1], "values": ONE},
        "a series": {"updates": [{"id": 1, "values": ONE}, {"id": 2, "values": ONE}]},
    }[busy]
    running = asyncio.create_task(_run(connected, "update_records", {"model": PARTNER, **given}))
    await asyncio.sleep(0.8)
    assert running.done()  # it does not wait on for a slot it may not use
    blocked.set()  # a write still waiting would go out now
    result = await running
    await asyncio.gather(*others, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert "write" not in [method for method, _ in database.done]
    if busy == "one write":
        assert "Nothing was changed" in result
    else:
        assert (result["success"], result["updated_count"]) == (False, 0)
        assert (result["failed"], result["not_tried"]) == (None, [1, 2])
    # Nor does it take a free slot when time is up; and the slots are free again.
    sent = server.executed
    with pytest.raises(OdooNotStarted):
        await real(PARTNER, "write", [[1], ONE], {}, write=True, start_by=writes._now() - 1)
    assert server.executed == sent
    assert await real(PARTNER, "write", [[1], ONE], {}, write=True) is True


@pytest.mark.asyncio
async def test_what_odoo_says_about_itself_stays_out_of_the_error(
    server: FakeOdoo, connected: Any
) -> None:
    database = Database(server)
    prefix = "Internal Server Error in MCPObjectController: "
    refusal = f"{prefix}No, see {server.url}/x of {DB} for {LOGIN} (Record: a.b(5,), User: 7)"

    def execute(request: Request) -> Reply:
        return fault(500, refusal) if request.rpc[4] == "write" else database.execute(request)

    server.execute = execute
    server.access = lambda r: ok(
        {"model": PARTNER, "enabled": True, "operations": dict.fromkeys(ALL, True)}
    )
    for arguments in (
        {"record_ids": [1], "values": ONE},
        {"updates": [{"id": 1, "values": ONE}]},
    ):
        shown = json.dumps(await _run(connected, "update_records", {"model": PARTNER, **arguments}))
        assert "Odoo error: No, see" in shown
        assert "(Record: a.b(5,))" in shown
        for hidden in ("127.0.0.1", DB, LOGIN, "User"):
            assert hidden not in shown
