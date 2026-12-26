"""The MCP server of oc8's own Odoo bridge, its files and its resources.

Everything runs against `odoo_module_server` over real sockets. The first part
calls the server's functions in this process; the last starts the bridge the
way oc8 does, as `python -m mcp_bridge`, and talks MCP to it over stdio.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import pytest_asyncio
from mcp.shared.exceptions import MCPError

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

from mcp_bridge import __main__ as entrypoint  # noqa: E402
from mcp_bridge import (  # noqa: E402
    attachments,
    errors,
    pdf,
    resources,
    server,
    tools,
    transport,
)
from mcp_bridge.errors import OdooRefused  # noqa: E402
from odoo_module_server import (  # noqa: E402
    DB,
    KEY,
    LOGIN,
    Drop,
    FakeOdoo,
    Reply,
    Request,
    fault,
    matches,
    ok,
    refused,
    rpc,
)

sys.path.remove(TESTS)
sys.path.remove(str(PLUGIN_ROOT))
_evict()

PARTNER, TAG, COUNTRY = "res.partner", "res.partner.category", "res.country"
ATTACHMENT, CLOSED = "ir.attachment", "ir.ui.menu"
NAME = "oc8 contract 20260101-000000"
EVERYTHING = frozenset({"read", "create", "write"})
WHEN = "2026-01-15 12:00:00"


def _load(name: str) -> dict[str, Any]:
    return json.loads((CONTRACT / f"{name}.json").read_text(encoding="utf-8"))


def f(kind: str, label: str = "", relation: str | None = None, **more: Any) -> dict[str, Any]:
    entry = {"type": kind, "string": label, "required": False, "readonly": False, "store": True}
    return entry | ({"relation": relation} if relation else {}) | more


SHOWN = {"readonly": True, "store": False}
COMMON = {
    "id": f("integer", "ID", readonly=True),
    "display_name": f("char", "Display Name", **SHOWN),
    "create_uid": f("many2one", "Created by", "res.users", readonly=True),
    "create_date": f("datetime", "Created on", readonly=True),
    "write_uid": f("many2one", "Last Updated by", "res.users", readonly=True),
    "write_date": f("datetime", "Last Updated on", readonly=True),
}
FIELDS: dict[str, dict[str, Any]] = {
    PARTNER: {
        **COMMON,
        "name": f("char", "Name"),
        "image_1920": f("binary", "Image"),
        "secret_file": f("binary", "File"),
    },
    TAG: {
        **COMMON,
        "name": f("char", "Name", required=True),
        "color": f("integer", "Color"),
        "parent_id": f("many2one", "Category", TAG),
        "child_ids": f("one2many", "Child Tags", TAG),
        "active": f("boolean", "Active"),
        "parent_path": f("char", "Parent Path"),
        "partner_ids": f("many2many", "Partners", PARTNER),
    },
    ATTACHMENT: {
        **COMMON,
        "name": f("char", "Name", required=True),
        "mimetype": f("char", "Mime Type", readonly=True),
        "file_size": f("integer", "File Size", readonly=True),
        "type": f("selection", "Type", required=True),
        "url": f("char", "Url"),
        "res_model": f("char", "Resource Model"),
        "res_id": f("many2one_reference", "Resource ID"),
        "res_field": f("char", "Resource Field"),
        "datas": f("binary", "File Content", **SHOWN),
    },
    COUNTRY: {
        **COMMON,
        "address_format": f(
            "text",
            "Layout in Reports",
            help="Display format to use for addresses belonging to this country.\n\n"
            "You can use python-style string pattern with all the fields of the address",
        ),
        "address_view_id": f(
            "many2one",
            "Input View",
            "ir.ui.view",
            help="Use this field if you want to replace the usual way to encode a complete "
            "address. Note that the address_format field is used",
        ),
        "code": f(
            "char",
            "Country Code",
            required=True,
            help="The ISO country code in two chars. \nYou can use this field for quick search.",
        ),
        "country_group_codes": f("json", "Country Group Codes", **SHOWN),
        "country_group_ids": f("many2many", "Country Groups", "res.country.group"),
        "currency_id": f("many2one", "Currency", "res.currency"),
        "image_url": f("char", "Flag", **SHOWN, help="Url of static flag image"),
        "is_mercado_pago_supported_country": f(
            "boolean", "Is Mercado Pago Supported Country", **SHOWN
        ),
        "is_stripe_supported_country": f("boolean", "Is Stripe Supported Country", **SHOWN),
        "name": f("char", "Country Name", required=True),
        "name_position": f(
            "selection",
            "Customer Name Position",
            selection=[["before", "Before Address"], ["after", "After Address"]],
            help="Determines where the customer/company name should be placed, i.e. after or "
            "before the address.",
        ),
        "phone_code": f("integer", "Country Calling Code"),
        "state_ids": f("one2many", "States", "res.country.state"),
        "state_required": f("boolean", "State Required"),
        "vat_label": f("char", "Vat Label", help="Use this field if you want to change vat label."),
        "zip_required": f("boolean", "Zip Required"),
    },
}
CONTENT = {
    920001: ("text", "text/plain", b"oc8 contract text"),
    920002: (
        "image",
        "image/png",
        base64.b64decode(_load("upload_attachment__image")["arguments"]["data"]),
    ),
    920003: ("binary", "application/octet-stream", bytes(range(16))),
    920004: (
        "pdf",
        "application/pdf",
        base64.b64decode(_load("upload_attachment__pdf")["arguments"]["data"]),
    ),
    920005: ("long_text", "text/plain", b"x" * 100_001),
}
PNG = CONTENT[920002][2]


def file_row(record_id: int, name: str, mimetype: str, data: bytes, **more: Any) -> dict[str, Any]:
    return {
        "id": record_id,
        "name": name,
        "mimetype": mimetype,
        "file_size": len(data),
        "type": "binary",
        "url": False,
        "res_model": PARTNER,
        "res_id": 900001,
        "res_field": False,
        "create_date": WHEN,
        "datas": base64.b64encode(data).decode() if data else False,
        **more,
    }


def _countries() -> dict[int, dict[str, Any]]:
    """In Odoo's order: the recorded page, then others to make up the total."""
    text = _load("resource_search__normal")["result"][0]["text"]
    page = [(int(i), name) for i, name in re.findall(r"^\[\d+\] ID (\d+): (.*)$", text, re.M)]
    rest = [(1000 + n, f"Country {n}") for n in range(251 - len(page))]
    return {i: {"id": i, "display_name": name} for i, name in [*page, *rest]}


class Odoo(FakeOdoo):
    """The module's server with a few tables behind it."""

    def __init__(self) -> None:
        super().__init__()
        self.fields = copy.deepcopy(FIELDS)
        self.rows: dict[str, dict[int, dict[str, Any]]] = {
            PARTNER: {
                900001: {"id": 900001, "name": NAME, "image_1920": False, "secret_file": False},
                900003: {"id": 900003, "name": f"{NAME} child 1"},
            },
            TAG: {
                910001: {
                    "id": 910001,
                    "display_name": f"{NAME} tag",
                    "name": f"{NAME} tag",
                    "color": 5,
                    "parent_id": False,
                    "child_ids": [],
                    "active": True,
                    "parent_path": "910001/",
                    "partner_ids": [900001],
                }
            },
            ATTACHMENT: {
                i: file_row(i, f"{NAME} {name}", kind, data)
                for i, (name, kind, data) in CONTENT.items()
            },
            COUNTRY: _countries(),
        }
        self.allowed: dict[str, frozenset[str]] = dict.fromkeys(self.fields, EVERYTHING)
        self.next_id = 0
        self.execute = self._execute
        self.access = self._access
        self.routes["/mcp/models"] = self._rest(
            lambda r: ok({"models": [{"model": m, "name": m} for m in self.fields]})
        )

    def _access(self, request: Request) -> Reply:
        model = request.path.split("/")[3]
        if model not in self.allowed and model != CLOSED:
            return refused(404, f"Model '{model}' not found in Odoo instance.")
        allowed = self.allowed.get(model, frozenset())
        operations = {o: o in allowed for o in ("read", "create", "write", "unlink")}
        return ok({"model": model, "enabled": bool(allowed), "operations": operations})

    def _execute(self, request: Request) -> Reply:
        *_, model, method, args, kwargs = request.rpc
        return rpc(getattr(self, f"do_{method}")(model, *args, **kwargs))

    def do_fields_get(self, model: str, attributes: list[str], allfields: Any = None) -> Any:
        return {
            name: {k: v for k, v in entry.items() if k in attributes}
            for name, entry in self.fields[model].items()
        }

    def _matching(self, model: str, domain: list[Any]) -> list[int]:
        return [i for i, row in self.rows[model].items() if matches(domain, row.__getitem__)]

    def do_search(
        self,
        model: str,
        domain: list[Any],
        offset: int = 0,
        limit: int | None = None,
        order: str = "",
        context: Any = None,
    ) -> Any:
        ids = self._matching(model, domain)
        if order:
            assert order == "id desc"
            ids.sort(reverse=True)
        return ids[offset : offset + limit if limit else None]

    def do_search_count(self, model: str, domain: list[Any]) -> int:
        return len(self._matching(model, domain))

    def do_read(self, model: str, ids: list[int], names: list[str], context: Any = None) -> Any:
        rows = self.rows[model]
        return [{"id": i, **{n: rows[i][n] for n in names}} for i in ids if i in rows]

    def do_create(self, model: str, values: Any) -> int:
        assert isinstance(values, dict)
        self.next_id += 1
        self.rows[model][self.next_id] = {"id": self.next_id, "display_name": "new", **values}
        return self.next_id

    def sent(self, method: str) -> list[tuple[Any, ...]]:
        """Model, arguments and keywords of every call of `method`."""
        calls = [r.rpc for r in self.requests if r.path == "/mcp/xmlrpc/object"]
        return [(c[3], c[5], c[6]) for c in calls if c[4] == method]


def _env(url: str, **changes: str) -> dict[str, str]:
    return {
        "ODOO_URL": url,
        "ODOO_DB": DB,
        "ODOO_USER": LOGIN,
        "ODOO_PASSWORD": KEY,
        "ODOO_API_KEY": KEY,
        **changes,
    }


@pytest_asyncio.fixture
async def odoo() -> AsyncIterator[Odoo]:
    fake = Odoo()
    await fake.start()
    yield fake
    await fake.stop()


@pytest_asyncio.fixture
async def bridge(odoo: Odoo) -> AsyncIterator[Any]:
    made = server.Bridge(_env(odoo.url))
    yield made
    await made.aclose()


def _wire(result: Any) -> dict[str, Any]:
    return result.model_dump(by_alias=True, mode="json", exclude_none=True)


async def _call(bridge: Any, name: str, /, **arguments: Any) -> dict[str, Any]:
    return _wire(await bridge.call_tool(name, arguments))


async def _refusal(bridge: Any, name: str, /, **arguments: Any) -> str:
    """The text of an error, without the words every error starts with."""
    answer = await _call(bridge, name, **arguments)
    assert answer["isError"] is True
    (block,) = answer["content"]
    before = f"Error executing tool {name}: "
    assert block["text"].startswith(before)
    return block["text"].removeprefix(before)


async def _result(bridge: Any, name: str, /, **arguments: Any) -> dict[str, Any]:
    answer = await _call(bridge, name, **arguments)
    assert answer["isError"] is False, answer
    schema = tools.BY_NAME[name].result
    jsonschema.validate(answer["structuredContent"], schema)
    return answer["structuredContent"]


# ---- the contract ------------------------------------------------------------


def test_tools_list_matches_the_contract() -> None:
    ours = {t["name"]: t for t in map(_wire, server._LISTED)}
    theirs = {t["name"]: t for t in _load("tools_list")["tools"]}
    assert ours.keys() == theirs.keys()
    added = {}
    for name, tool in theirs.items():
        assert ours[name]["inputSchema"] == tool["inputSchema"], name
        assert ours[name]["annotations"] == tool["annotations"], name
        schema = copy.deepcopy(ours[name]["outputSchema"])
        new = schema["properties"].keys() - tool["outputSchema"]["properties"].keys()
        for key in new:
            assert key not in schema["required"]
            del schema["properties"][key]
        assert schema == tool["outputSchema"], name
        if new:
            added[name] = new
    assert added == {
        "aggregate_records": {"note"},
        "create_record": {"note"},
        "create_records": {"note"},
        "update_record": {"note"},
        "update_records": {"note", "failed", "not_tried"},
    }


def test_resource_templates_match_the_contract() -> None:
    ours = [{k: t[k] for k in ("uriTemplate", "mimeType")} for t in map(_wire, server._TEMPLATES)]
    assert ours == _load("tools_list")["resource_templates"]


def test_descriptions_say_what_matters() -> None:
    said = {t.name: t.description for t in tools.TOOLS}
    assert all(20 < len(text) < 1100 for text in said.values())
    writing = [t.name for t in tools.TOOLS if not t.read_only]
    assert all("outcome is unknown" in said[name] for name in writing)
    for name in ("create_records", "update_records", "search_records"):
        assert "100" in said[name]
    assert "real number" in said["search_records"]
    for name in ("create_record", "create_records", "update_record", "update_records"):
        assert "[0, 0, {values}]" in said[name]
        assert "Properties are replaced as a whole" in said[name]
        assert "such as order lines, are deleted or detached" in said[name]
        assert "Times are UTC" in said[name]
    for name in ("search_records", "aggregate_records", "get_record"):
        assert "Times are UTC" in said[name]
    assert "only internal users" in said["post_message"]
    assert "everyone in `partner_ids`, customers included" in said["post_message"]


ALL_CASES = sorted(p.stem for p in CONTRACT.glob("*.json") if p.stem != "tools_list")
OWN_PREFIXES = (
    "read_attachment",
    "list_record_attachments",
    "upload_attachment",
    "list_resource_templates",
    "resource",
    "unknown_tool",
    "search_records__missing_model",
)
#: Same as recorded except for what the reason says; each has its own test.
OWN_TEST = {
    "list_resource_templates__normal": "the recorded texts are the other package's prose",
    "search_records__missing_model": "recorded as a dump of the validation library",
}
CASES = [c for c in ALL_CASES if c.startswith(OWN_PREFIXES) and c not in OWN_TEST]


def _as_recorded(value: Any, odoo: Odoo) -> Any:
    text = json.dumps(value).replace(odoo.url, "https://odoo.example.com")
    return json.loads(text.replace("x" * 100_000, "xxx"))


@pytest.mark.parametrize("name", CASES)
@pytest.mark.asyncio
async def test_the_result_is_the_recorded_one(name: str, odoo: Odoo, bridge: Any) -> None:
    case = _load(name)
    arguments = dict(case["arguments"])
    if str(arguments.get("data", "")).startswith("<100001"):
        arguments["data"] = base64.b64encode(b"x" * 100_001).decode()
    if name in ("read_attachment__binary_field", "resource_field__image"):
        odoo.rows[PARTNER][900001]["image_1920"] = base64.b64encode(PNG).decode()
    if case["tool"] == "upload_attachment" and not case["is_error"]:
        odoo.next_id = case["result"]["attachment_id"] - 1

    if case["tool"] == "resources/read":
        if case["is_error"]:
            with pytest.raises(MCPError) as caught:
                await bridge.read_resource(arguments["uri"])
            error = caught.value.error
            assert {"code": error.code, "message": error.message, "data": error.data} == case[
                "result"
            ]
            return
        found = await bridge.read_resource(arguments["uri"])
        (recorded,) = case["result"]
        assert found.mimetype == recorded["mimeType"]
        assert (found.text, found.blob) == (recorded.get("text"), recorded.get("blob"))
        return

    answer = _as_recorded(await _call(bridge, case["tool"], **arguments), odoo)
    assert answer["isError"] is case["is_error"]
    if case["is_error"]:
        assert answer["content"] == [{"type": "text", "text": case["result"]}]
        assert "structuredContent" not in answer
        return
    assert answer["structuredContent"] == case["result"]
    if "content" in case:
        assert answer["content"] == case["content"]
    else:
        (block,) = answer["content"]
        assert json.loads(block["text"]) == case["result"]


def test_every_case_is_compared_or_has_a_reason() -> None:
    mine = {c for c in ALL_CASES if c.startswith(OWN_PREFIXES)}
    assert mine == {*CASES, *OWN_TEST}


@pytest.mark.parametrize("name", [c for c in ALL_CASES if not c.startswith(OWN_PREFIXES)])
def test_the_arguments_and_results_of_all_other_cases_fit(name: str) -> None:
    """The functions are compared elsewhere; here, that the server lets the
    arguments through as they are, and that oc8 will accept the result."""
    case = _load(name)
    tool = tools.BY_NAME[case["tool"]]
    assert tools.checked_arguments(tool, case["arguments"]) == case["arguments"]
    if not case["is_error"]:
        jsonschema.validate(case["result"], tool.result)


@pytest.mark.asyncio
async def test_a_missing_argument_is_named(bridge: Any, odoo: Odoo) -> None:
    case = _load("search_records__missing_model")
    assert await _refusal(bridge, case["tool"], **case["arguments"]) == "Missing argument 'model'."
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_resource_templates_have_the_recorded_structure(bridge: Any) -> None:
    recorded = _load("list_resource_templates__normal")["result"]
    ours = await _result(bridge, "list_resource_templates")
    assert ours.keys() == recorded.keys()
    for mine, theirs in zip(ours["templates"], recorded["templates"], strict=True):
        assert mine.keys() == theirs.keys()
        assert mine["uri_template"] == theirs["uri_template"]
        assert mine["example"] == theirs["example"]
        assert mine["parameters"].keys() == theirs["parameters"].keys()
        assert (mine["note"] is None) == (theirs["note"] is None)
    assert ours["total_models"] == len(FIELDS)
    assert ours["enabled_models"] == list(FIELDS)


@pytest.mark.asyncio
async def test_only_ten_models_are_named_as_examples(bridge: Any, odoo: Odoo) -> None:
    odoo.fields = {f"x.m{n}": {} for n in range(12)}
    ours = await _result(bridge, "list_resource_templates")
    assert (len(ours["enabled_models"]), ours["total_models"]) == (10, 12)


# ---- arguments ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("create_record", {}, "Missing argument 'model', 'values'."),
        ("get_record", {"model": "a", "record_id": "5.5"}, "'record_id' must be a whole number, n"),
        ("get_record", {"model": "a", "record_id": "five"}, "'record_id' must be a whole number"),
        ("get_record", {"model": "a", "record_id": ""}, "'record_id' must be a whole number"),
        ("get_record", {"model": "a", "record_id": "9" * 5000}, "'record_id' must be a whole n"),
        ("get_record", {"model": "a", "record_id": True}, "'record_id' must be a whole number"),
        ("get_record", {"model": "a", "record_id": 5.5}, "a whole number, not a decimal number"),
        ("get_record", {"model": "a", "record_id": None}, "a whole number, not null"),
        ("get_record", {"model": 5, "record_id": 5}, "'model' must be a text, not a whole number"),
        ("search_records", {"model": "a", "fields": "name"}, "'fields' must be a list, not a text"),
        ("search_records", {"model": "a", "fields": ["b", 1]}, "'fields[1]' must be a text"),
        ("search_records", {"model": "a", "domain": {"a": 1}}, "'domain' must be a list"),
        ("search_records", {"model": "a", "fields": '["b", 1]'}, "'fields[1]' must be a text"),
        ("search_records", {"model": "a", "fields": '{"b": 1}'}, "'fields' must be a list"),
        ("search_records", {"model": "a", "context": "de_DE"}, "'context' must be an object"),
        ("search_records", {"model": "a", "context": "[" * 9999}, "'context' must be an object"),
        ("aggregate_records", {"model": "a", "aggregates": "[]"}, "'aggregates' must be a list"),
        ("update_records", {"model": "a", "record_ids": "[1]"}, "'record_ids' must be a list"),
        ("update_records", {"model": "a", "updates": "[]"}, "'updates' must be a list, not a text"),
        ("create_records", {"model": "a", "records": "[]"}, "'records' must be a list, not a text"),
        ("search_records", {"model": "a", "context": {"tz": 1}}, "'context.tz' must be a text"),
        ("create_record", {"model": "a", "values": "{}"}, "'values' must be an object, not a text"),
        ("create_records", {"model": "a", "records": [[]]}, "'records[0]' must be an object"),
        ("post_message", {"model": "a", "record_id": 1, "body": "b", "body_is_html": "no"}, "true"),
        ("list_models", {"limit": 1}, "Unknown argument 'limit'. It takes none."),
        ("delete_record", {"model": "a", "id": 1}, "Unknown argument 'id'. It takes model, record"),
    ],
)
@pytest.mark.asyncio
async def test_a_wrong_argument_is_named_in_plain_words(
    tool: str, arguments: dict[str, Any], message: str, bridge: Any, odoo: Odoo
) -> None:
    text = await _refusal(bridge, tool, **arguments)
    assert message in text
    assert len(text) < 200
    assert "pydantic" not in text
    assert odoo.requests == []


def test_a_wrong_argument_is_not_quoted() -> None:
    with pytest.raises(OdooRefused) as caught:
        tools.checked_arguments(tools.BY_NAME["get_record"], {"model": "a", "record_id": "secret"})
    assert "secret" not in str(caught.value)


def _checked(tool: str, **given: Any) -> dict[str, Any]:
    return tools.checked_arguments(tools.BY_NAME[tool], given)


@pytest.mark.parametrize("five", [5, 5.0, "5", " 5 "], ids=repr)
def test_a_whole_number_may_be_written_in_several_ways(five: Any) -> None:
    def same(found: Any, expected: Any) -> bool:
        return repr(found) == repr(expected)  # 5 and 5.0 are equal

    assert same(_checked("get_record", record_id=five, model="a")["record_id"], 5)
    found = _checked("search_records", model="a", limit=five, offset=five)
    assert same((found["limit"], found["offset"]), (5, 5))
    assert same(_checked("update_records", model="a", record_ids=[five])["record_ids"], [5])
    context = {"allowed_company_ids": [five]}
    assert same(
        _checked("get_record", model="a", record_id=1, context=context)["context"],
        {"allowed_company_ids": [5]},
    )
    updates = [{"id": five, "values": {"ref": "5", "color": 5.0}}]
    found = _checked("update_records", model="a", updates=updates)
    assert same(found["updates"], [{"id": 5, "values": {"ref": "5", "color": 5.0}}])


def test_null_means_the_default_of_an_optional_argument() -> None:
    assert _checked("search_records", model="a", offset=None) == {"model": "a"}
    given = {"model": "a", "record_id": 1, "body": "b"}
    nulls = dict.fromkeys(("subtype", "message_type", "body_is_html"))
    assert _checked("post_message", **given, **nulls) == given


def test_some_lists_may_be_sent_as_json_text() -> None:
    found = _checked("search_records", model="a", fields='["name"]', context='{"lang": "de_DE"}')
    assert (found["fields"], found["context"]) == (["name"], {"lang": "de_DE"})
    assert _checked("aggregate_records", model="a", groupby='["state"]')["groupby"] == ["state"]
    assert _checked("search_records", model="a", fields="null", context=" ") == {
        "model": "a",
        "fields": None,
        "context": None,
    }


@pytest.mark.parametrize(
    ("tool", "arguments", "place"),
    [
        ("search_records", {"model": "a", "domain": '["\\ud800"]'}, "domain"),
        ("search_records", {"model": "a", "domain": [["name", "=", "\ud800"]]}, "domain"),
        ("search_records", {"model": "a", "fields": '["\\ud800"]'}, "fields"),
        ("search_records", {"model": "a", "context": '{"\\ud800": 1}'}, "context"),
        ("create_record", {"model": "a", "values": {"name": "a\udfffb"}}, "values"),
        ("get_record", {"model": "\ud800", "record_id": 1}, "model"),
    ],
)
@pytest.mark.asyncio
async def test_halves_of_characters_are_refused(
    tool: str, arguments: dict[str, Any], place: str, bridge: Any, odoo: Odoo
) -> None:
    text = await _refusal(bridge, tool, **arguments)
    assert f"'{place}' holds half of a character" in text
    assert odoo.requests == []


def _sendable(answer: Any) -> str:
    return answer.model_dump_json(by_alias=True, exclude_none=True)


@pytest.mark.asyncio
async def test_no_answer_holds_halves_of_characters(
    bridge: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SDK cannot encode them, and the process would end."""
    half = "a\ud800b"

    async def answers(backend: Any) -> Any:
        return {half: [half, {"x": (half,)}]}

    async def refuses(backend: Any) -> Any:
        raise OdooRefused(half)

    tool = tools.BY_NAME["list_models"]
    for run in (answers, refuses):
        changed = tools.BridgeTool(tool.name, run, "", tool.arguments, tool.result)
        monkeypatch.setitem(tools.BY_NAME, tool.name, changed)
        assert "a?b" in _sendable(await bridge.call_tool(tool.name, {}))
    assert "a?b" in _sendable(await bridge.call_tool(half, {}))
    file = attachments.FileAnswer({"uri": half, "kind": "text", "mimetype": "t", "text": half})
    assert "a?b" in _sendable(server._answered(file))

    with pytest.raises(MCPError) as caught:
        await bridge.read_resource(f"odoo://{half}")
    assert "a?b" in _sendable(caught.value.error)

    async def content(backend: Any, uri: str) -> Any:
        return resources.Content("text/plain", half)

    monkeypatch.setattr(resources, "read_resource", content)
    assert (await bridge.read_resource("odoo://x")).text == "a?b"


# ---- errors ------------------------------------------------------------------

SECRET = "Jane Doe owes 4711"


@pytest.mark.asyncio
async def test_an_exception_becomes_a_tool_error(
    bridge: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(backend: Any) -> Any:
        raise KeyError(SECRET)

    tool = tools.BY_NAME["list_models"]
    changed = tools.BridgeTool("list_models", broken, "", tool.arguments, tool.result)
    monkeypatch.setitem(tools.BY_NAME, "list_models", changed)
    with caplog.at_level(logging.DEBUG):
        text = await _refusal(bridge, "list_models")
    assert "Nothing was changed" in text
    assert SECRET not in text + caplog.text
    assert "KeyError" in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("before_it_left", [True, False])
@pytest.mark.asyncio
async def test_an_exception_around_a_write_says_whether_it_may_have_left(
    before_it_left: bool, bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> Any:
        raise ValueError(SECRET)

    monkeypatch.setattr(attachments, "_checked_size" if before_it_left else "changed_ids", broken)
    text = await _refusal(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name="a", data="YQ=="
    )
    assert SECRET not in text
    assert len(odoo.sent("create")) == (not before_it_left)
    assert ("Nothing was changed" in text) is before_it_left
    assert ("may or may not have been carried out" in text) is not before_it_left


@pytest.mark.asyncio
async def test_a_refused_write_does_not_count_as_one_that_left(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    odoo.do_create = lambda *_: 1 / 0  # type: ignore[method-assign]
    odoo.execute = lambda r: fault(2, "no") if r.rpc[4] == "create" else Odoo._execute(odoo, r)
    answer = await bridge.call_tool(
        "upload_attachment",
        {"model": PARTNER, "record_id": 900001, "name": "a", "data": "YQ=="},
    )
    assert answer.content[0].text.endswith("Odoo error: no")
    assert answer.meta[server.NOTHING_CHANGED] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "unchanged"),
    [
        (errors.OdooRefused("no"), True),
        (errors.OdooUnreachable(), True),
        (errors.OdooRateLimited(3), True),
        (errors.WriteOutcomeUnknown(), False),
        (KeyError("x"), False),
    ],
    ids=lambda v: type(v).__name__,
)
async def test_a_failed_create_says_whether_it_changed_nothing(
    bridge: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, unchanged: bool
) -> None:
    call = server.ModuleBackend.call

    async def failing(self: Any, model: str, method: str, *args: Any, **kwargs: Any) -> Any:
        if method == "create":
            raise error
        return await call(self, model, method, *args, **kwargs)

    monkeypatch.setattr(server.ModuleBackend, "call", failing)
    given = {"model": PARTNER, "records": [{"name": "a"}]}
    answer = await bridge.call_tool("create_records", given)
    assert answer.is_error is True
    assert (server.NOTHING_CHANGED in (answer.meta or {})) is unchanged
    # Refused before anything is sent.
    given["records"] = [{"nope": 1}]
    answer = await bridge.call_tool("create_records", given)
    assert answer.meta[server.NOTHING_CHANGED] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (errors.OdooRefused("no"), True),
        (errors.OdooRefused("too slow", unclear=True), False),
        (errors.OdooAccessDenied(), True),
        (errors.OdooLoginRefused(), True),
        (errors.OdooNotConfigured(), True),
        (errors.OdooUnreachable("Odoo did not answer in time."), False),
        (errors.OdooRateLimited(3), False),
        (KeyError("x"), False),
    ],
    ids=lambda v: str(v),
)
async def test_a_failed_read_says_whether_it_was_refused(
    bridge: Any, monkeypatch: pytest.MonkeyPatch, error: Exception, refused: bool
) -> None:
    async def failing(*_: Any, **__: Any) -> Any:
        raise error

    monkeypatch.setattr(server.ModuleBackend, "call", failing)
    answer = await bridge.call_tool("search_records", {"model": PARTNER})
    assert answer.is_error is True
    assert (server.REFUSED in answer.meta) is refused


@pytest.mark.asyncio
async def test_an_exception_in_a_resource_is_hidden_too(
    bridge: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def broken(*_: Any) -> Any:
        raise KeyError(SECRET)

    monkeypatch.setattr(resources, "read_resource", broken)
    with caplog.at_level(logging.DEBUG), pytest.raises(MCPError) as caught:
        await bridge.read_resource("odoo://res.partner/count")
    assert caught.value.code == -32603
    assert SECRET not in caught.value.message + caplog.text


@pytest.mark.asyncio
async def test_updates_that_stopped_half_way_are_an_error_with_a_result(
    bridge: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = {
        "success": False,
        "updated_count": 1,
        "records": [{"id": 1}],
        "message": "Only 1 of 3",
        "failed": {"id": 2, "outcome": "unknown", "reason": "r"},
        "not_tried": [3],
    }

    async def stopped(backend: Any, **_: Any) -> Any:
        return result

    tool = tools.BY_NAME["update_records"]
    changed = tools.BridgeTool(tool.name, stopped, "", tool.arguments, tool.result)
    monkeypatch.setitem(tools.BY_NAME, tool.name, changed)
    answer = await _call(bridge, "update_records", model="a", updates=[])
    assert answer["isError"] is True
    assert answer["structuredContent"] == result
    assert json.loads(answer["content"][0]["text"]) == result
    jsonschema.validate(result, tool.result)


@pytest.mark.parametrize("missing", ["ODOO_URL", "ODOO_DB"])
@pytest.mark.asyncio
async def test_a_missing_setting_is_told_by_every_call(missing: str) -> None:
    made = server.Bridge(_env("http://127.0.0.1:1", **{missing: ""}))
    for _ in range(2):
        text = await _refusal(made, "list_models")
        assert "is missing" in text
        assert "Odoo login in oc8" in text
    with pytest.raises(MCPError, match="is missing"):
        await made.read_resource("odoo://res.partner/count")
    await made.aclose()


# ---- files -------------------------------------------------------------------


def _add(odoo: Odoo, mimetype: str, data: bytes, **more: Any) -> int:
    record_id = 500 + len(odoo.rows[ATTACHMENT])
    odoo.rows[ATTACHMENT][record_id] = file_row(record_id, "file", mimetype, data, **more)
    return record_id


@pytest.mark.asyncio
async def test_a_file_needs_access_to_both_models(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "text/plain", b"hidden", res_model=CLOSED)
    text = await _refusal(bridge, "read_attachment", attachment_id=file_id)
    assert text == (
        f"Access denied: attachment {file_id} belongs to '{CLOSED}', which is not accessible "
        "via MCP"
    )
    with pytest.raises(MCPError) as caught:
        await bridge.read_resource(f"odoo://attachment/{file_id}")
    assert caught.value.code == -32603
    assert all("datas" not in args[1] for _, args, _ in odoo.sent("read"))


@pytest.mark.asyncio
async def test_a_file_needs_access_to_attachments(bridge: Any, odoo: Odoo) -> None:
    del odoo.allowed[ATTACHMENT]
    odoo.allowed[ATTACHMENT] = frozenset()
    text = await _refusal(bridge, "read_attachment", attachment_id=920001)
    assert text == f"Access denied: Model '{ATTACHMENT}' is not enabled for MCP access."
    assert odoo.executed == 0


@pytest.mark.asyncio
async def test_the_content_of_a_hidden_field_is_not_an_open_attachment(
    bridge: Any, odoo: Odoo
) -> None:
    hidden = _add(odoo, "text/plain", b"hidden", res_field="not_visible")
    visible = _add(odoo, "text/plain", b"shown", res_field="image_1920")
    assert "cannot see" in await _refusal(bridge, "read_attachment", attachment_id=hidden)
    assert (await _result(bridge, "read_attachment", attachment_id=visible))["text"] == "shown"


@pytest.mark.asyncio
async def test_a_file_that_belongs_to_nothing_can_be_read(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "text/plain", b"loose", res_model=False, res_id=0)
    assert (await _result(bridge, "read_attachment", attachment_id=file_id))["text"] == "loose"


@pytest.mark.asyncio
async def test_a_large_file_is_not_fetched(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "text/plain", b"x", file_size=attachments.MAX_FILE_BYTES + 1)
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["kind"], found["text"]) == ("link", None)
    assert "larger than 11 MiB" in found["note"]
    assert all("datas" not in args[1] for _, args, _ in odoo.sent("read"))
    with pytest.raises(MCPError, match="larger than 11 MiB"):
        await bridge.read_resource(f"odoo://attachment/{file_id}")


@pytest.mark.asyncio
async def test_a_file_larger_than_it_says_gets_the_same_words(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transport, "MAX_ANSWER_BYTES", 50_000)
    file_id = _add(odoo, "text/plain", b"x" * 60_000, file_size=10)
    odoo.rows[PARTNER][900001]["image_1920"] = base64.b64encode(b"x" * 60_000).decode()
    uri = "odoo://res.partner/record/900001/image_1920"
    for arguments in ({"attachment_id": file_id}, {"uri": uri}):
        found = await _result(bridge, "read_attachment", **arguments)
        assert found["kind"] == "link"
        assert "larger than 11 MiB" in found["note"]


@pytest.mark.asyncio
async def test_the_largest_file_allowed_fits_into_an_answer() -> None:
    assert (attachments.MAX_FILE_BYTES + 2) // 3 * 4 < transport.MAX_ANSWER_BYTES - 100_000


@pytest.mark.parametrize(
    ("mimetype", "data", "kind", "text"),
    [
        ("text/csv; charset=utf-8", "ä;b".encode(), "text", "ä;b"),
        ("text/plain", b"\xef\xbb\xbfbom", "text", "bom"),
        ("text/plain", "Grüße".encode("cp1252"), "text", "Grüße"),
        ("text/plain", "Grüße".encode("utf-16"), "text", "Grüße"),
        ("application/json", b"{}", "text", "{}"),
        ("text/plain", b"\x00\x01", "link", None),
        ("image/png", b"<script>", "link", None),
        ("image/tiff", b"II*\x00", "link", None),
        ("text/plain", b"", "link", None),
        ("application/pdf", b"no pdf", "link", None),
    ],
)
@pytest.mark.asyncio
async def test_a_file_is_shown_as_what_it_is(
    mimetype: str, data: bytes, kind: str, text: str | None, bridge: Any, odoo: Odoo
) -> None:
    file_id = _add(odoo, mimetype, data)
    answer = await _call(bridge, "read_attachment", attachment_id=file_id)
    found = answer["structuredContent"]
    assert (found["kind"], found["text"]) == (kind, text)
    assert (found["note"] is None) == (kind == "text")
    assert [block["type"] for block in answer["content"]] == ["text"]


@pytest.mark.asyncio
async def test_a_file_that_is_only_linked_is_not_fetched(bridge: Any, odoo: Odoo) -> None:
    assert (await _result(bridge, "read_attachment", attachment_id=920003))["kind"] == "link"
    assert all("datas" not in args[1] for _, args, _ in odoo.sent("read"))


@pytest.mark.asyncio
async def test_a_web_link_is_named_and_not_fetched(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "text/plain", b"", type="url", url="https://example.com/a")
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert found["kind"] == "link"
    assert "https://example.com/a" in found["note"]


@pytest.mark.asyncio
async def test_a_text_in_a_field_is_recognised(bridge: Any, odoo: Odoo) -> None:
    for data, mimetype in ((b"plain", "text/plain"), (b"<svg >", "image/svg+xml")):
        odoo.rows[PARTNER][900001]["secret_file"] = base64.b64encode(data).decode()
        uri = "odoo://res.partner/record/900001/secret_file"
        found = await _result(bridge, "read_attachment", uri=uri)
        assert (found["mimetype"], found["text"]) == (mimetype, data.decode())


@pytest.mark.asyncio
async def test_files_of_fields_are_not_listed(bridge: Any, odoo: Odoo) -> None:
    _add(odoo, "image/png", PNG, res_field="image_1920")
    found = await _result(bridge, "list_record_attachments", model=PARTNER, record_id=900001)
    assert found["total"] == 5


@pytest.mark.asyncio
async def test_a_long_list_says_that_it_is_cut(bridge: Any, odoo: Odoo) -> None:
    for _ in range(100):
        _add(odoo, "text/plain", b"x")
    found = await _result(bridge, "list_record_attachments", model=PARTNER, record_id=900001)
    assert (len(found["attachments"]), found["total"]) == (100, 105)
    assert "newest 100 of 105" in found["note"]


# ---- uploads -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_upload_is_sent_once_with_exactly_these_values(bridge: Any, odoo: Odoo) -> None:
    await _result(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name="a.txt", data="YQ=="
    )
    values = {"name": "a.txt", "datas": "YQ==", "res_model": PARTNER, "res_id": 900001}
    assert odoo.sent("create") == [(ATTACHMENT, [values], {})]


@pytest.mark.asyncio
async def test_an_upload_without_an_answer_is_unknown_and_not_repeated(
    bridge: Any, odoo: Odoo
) -> None:
    def lost(request: Request) -> Reply:
        answer = Odoo._execute(odoo, request)
        if request.rpc[4] == "create":
            raise Drop
        return answer

    odoo.execute = lost
    text = await _refusal(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name="a", data="YQ=="
    )
    assert "may or may not have been carried out" in text
    assert len(odoo.sent("create")) == 1


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ("YQ==\n", "is not valid base64"),
        ("YQ", "is not valid base64"),
        ("YQ==YQ==", "is not valid base64"),
        ("Y_-=", "is not valid base64"),
        ("ä", "is not valid base64"),
        ("DATA:text/plain;base64,YQ==", "without the 'data:"),
    ],
)
@pytest.mark.asyncio
async def test_data_that_is_not_strict_base64_is_refused(
    data: str, message: str, bridge: Any, odoo: Odoo
) -> None:
    text = await _refusal(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name="a", data=data
    )
    assert message in text
    assert odoo.sent("create") == []


@pytest.mark.asyncio
async def test_a_large_upload_is_refused_before_it_is_sent(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 10)
    upload = {"model": PARTNER, "record_id": 900001, "name": "a"}
    for size in (11, 12, 13, 1000):
        data = base64.b64encode(b"x" * size).decode()
        assert "larger than" in await _refusal(bridge, "upload_attachment", **upload, data=data)
    assert odoo.sent("create") == []
    data = base64.b64encode(b"x" * 10).decode()
    assert (await _result(bridge, "upload_attachment", **upload, data=data))["size"] == 10


@pytest.mark.parametrize(
    ("model", "operation"), [(PARTNER, "write"), (PARTNER, "read"), (ATTACHMENT, "create")]
)
@pytest.mark.asyncio
async def test_an_upload_needs_the_right_to_change_the_record(
    model: str, operation: str, bridge: Any, odoo: Odoo
) -> None:
    odoo.allowed[model] = EVERYTHING - {operation}
    text = await _refusal(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name="a", data="YQ=="
    )
    assert f"Operation '{operation}' not allowed on model '{model}'" in text
    assert odoo.sent("create") == []


@pytest.mark.asyncio
async def test_a_file_needs_a_name(bridge: Any, odoo: Odoo) -> None:
    text = await _refusal(
        bridge, "upload_attachment", model=PARTNER, record_id=900001, name=" ", data="YQ=="
    )
    assert "needs a name" in text


# ---- PDFs --------------------------------------------------------------------


def _pdf(*texts: str, extra: bytes = b"") -> bytes:
    kids = " ".join(f"{10 + 2 * n} 0 R" for n in range(len(texts)))
    parts = [
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n",
        f"2 0 obj<</Type/Pages/Kids[{kids}]/Count {len(texts)}>>endobj\n".encode(),
        b"3 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n",
    ]
    for n, text in enumerate(texts):
        stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode() + extra
        parts.append(
            f"{10 + 2 * n} 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]"
            f"/Contents {11 + 2 * n} 0 R/Resources<</Font<</F1 3 0 R>>>>>>endobj\n"
            f"{11 + 2 * n} 0 obj<</Length {len(stream)}>>stream\n".encode()
            + stream
            + b"\nendstream endobj\n"
        )
    return b"".join([*parts, b"trailer<</Root 1 0 R>>\n%%EOF\n"])


@pytest.mark.asyncio
async def test_a_pdf_of_several_pages(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "application/pdf", _pdf("one", "two"))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["kind"], found["text"], found["note"]) == ("extracted_text", "one\n\ntwo", None)


@pytest.mark.asyncio
async def test_a_pdf_with_too_many_pages_says_so(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdf, "MAX_PAGES", 2)
    file_id = _add(odoo, "application/pdf", _pdf("one", "two", "three"))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["text"], found["truncated"]) == ("one\n\ntwo", True)
    assert "first 2 of 3 pages" in found["note"]


@pytest.mark.asyncio
async def test_a_long_pdf_is_cut(bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attachments, "MAX_TEXT_CHARS", 5)
    file_id = _add(odoo, "application/pdf", _pdf("one", "two", "three"))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["text"], found["truncated"]) == ("one\n\n", True)
    assert "first 5 characters" in found["note"]


def _program(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, on_page_3: str) -> None:
    """The real program, with a third page that behaves as told."""
    path = tmp_path / "program.py"
    source = pdf._PROGRAM.read_text()
    changed = source.replace("page.extract_text()", "_extract(page)")
    assert changed != source
    extra = f"""
def _extract(page):
    text = page.extract_text()
    if text.strip() == "three":
        {on_page_3}
    return text


if __name__ == "__main__":"""
    path.write_text(changed.replace('\nif __name__ == "__main__":', extra))
    monkeypatch.setattr(pdf, "_PROGRAM", path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "on_page_3",
    [
        "raise ValueError",
        "raise MemoryError",
        "raise RecursionError",
        "import os; os.abort()",
        "import os; os._exit(0)",
        "time.sleep(60)",
        "\n        while True: pass",
    ],
)
async def test_the_pages_before_a_bad_one_are_kept(
    bridge: Any,
    odoo: Odoo,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    on_page_3: str,
) -> None:
    _program(monkeypatch, tmp_path, on_page_3)
    monkeypatch.setattr(pdf, "KILL_SECONDS", 3.0)
    file_id = _add(odoo, "application/pdf", _pdf("one", "two", "three", "four"))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["kind"], found["text"]) == ("extracted_text", "one\n\ntwo")
    assert found["truncated"] is True
    assert "first 2 of 4 pages" in found["note"]
    assert "page 3" in found["note"]


@pytest.mark.asyncio
async def test_a_pdf_whose_first_page_is_bad_is_a_link(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _program(monkeypatch, tmp_path, "raise ValueError")
    file_id = _add(odoo, "application/pdf", _pdf("three", "four"))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["kind"], found["text"]) == ("link", None)
    assert "No text could be taken" in found["note"]


def test_the_pdf_program_may_use_512_mib() -> None:
    assert "MAX_MEMORY = 512 * 1024 * 1024\n" in pdf._PROGRAM.read_text()


@pytest.mark.asyncio
async def test_a_pdf_without_text_is_a_link(bridge: Any, odoo: Odoo) -> None:
    file_id = _add(odoo, "application/pdf", _pdf(""))
    found = await _result(bridge, "read_attachment", attachment_id=file_id)
    assert (found["kind"], found["text"]) == ("link", None)
    assert "scan" in found["note"]


@pytest.mark.asyncio
async def test_a_pdf_that_takes_too_long_is_ended_and_holds_nobody_up(
    bridge: Any, odoo: Odoo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The alarm ends it should pytest be killed before the bridge ends it.
    program = "import signal, sys\nsignal.alarm(30)\nsys.stdin.buffer.read()\nwhile True: pass\n"
    path = tmp_path / "slow.py"
    path.write_text(program)
    monkeypatch.setattr(pdf, "_PROGRAM", path)
    monkeypatch.setattr(pdf, "KILL_SECONDS", 1.0)
    started: list[Any] = []
    create = asyncio.create_subprocess_exec

    async def noted(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["env"] == {}
        started.append(await create(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", noted)
    slow = asyncio.ensure_future(_result(bridge, "read_attachment", attachment_id=920004))
    await _until(lambda: started)
    begun = time.monotonic()
    await _result(bridge, "read_attachment", attachment_id=920001)
    assert time.monotonic() - begun < 0.5
    found = await slow
    assert found["kind"] == "link"
    assert "too long" in found["note"]
    assert started[0].returncode == -9
    # Ended as well when the caller gives up.
    cancelled = asyncio.ensure_future(_call(bridge, "read_attachment", attachment_id=920004))
    await _until(lambda: len(started) == 2)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert started[1].returncode == -9


# ---- resources ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_record_with_links_and_empty_values(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[TAG][910001] |= {
        "parent_id": [7, "Parent"],
        "active": False,
        "color": 0,
        "parent_path": False,
        "partner_ids": list(range(1, 102)),
    }
    text = (await bridge.read_resource("odoo://res.partner.category/record/910001")).text
    assert "  parent_id: Parent (ID 7)\n" in text
    assert "  active: No\n" in text
    assert "  color: 0\n" in text
    assert "  parent_path: Not set\n" in text
    assert "  partner_ids: 101 record(s)\n" in text
    assert "100, 101" not in text


@pytest.mark.asyncio
async def test_a_record_leaves_out_what_odoo_cannot_compute(bridge: Any, odoo: Odoo) -> None:
    def execute(request: Request) -> Reply:
        *_, method, args, _ = request.rpc
        if method == "read" and {"color", "partner_ids"} & set(args[1]):
            return fault(1, "Odoo error: division by zero")
        return odoo._execute(request)

    odoo.execute = execute
    text = (await bridge.read_resource("odoo://res.partner.category/record/910001")).text
    assert f"Name: {NAME} tag" in text
    assert "  active: Yes\n" in text
    assert "  color:" not in text
    assert "Not shown: color, partner_ids" in text
    assert "division by zero" in text


@pytest.mark.asyncio
async def test_a_model_without_records(bridge: Any, odoo: Odoo) -> None:
    odoo.rows[COUNTRY] = {}
    text = (await bridge.read_resource("odoo://res.country/search")).text
    assert text.endswith("No records found.")
    odoo.rows[COUNTRY] = {1: {"id": 1, "display_name": "One"}}
    text = (await bridge.read_resource("odoo://res.country/search")).text
    assert "Page 1 of 1\nShowing records 1-1 of 1\n" in text
    assert "Next page" not in text


@pytest.mark.parametrize(
    "uri",
    [
        "odoo://res.partner/record/x",
        "odoo://res.partner/count?domain=[]",
        "odoo://res.partner/record/5/../../ir.ui.menu/fields",
        "odoo://res.partner/count\n",
        "https://example.com",
    ],
)
@pytest.mark.asyncio
async def test_any_other_address_is_unknown(uri: str, bridge: Any, odoo: Odoo) -> None:
    with pytest.raises(MCPError) as caught:
        await bridge.read_resource(uri)
    assert caught.value.code == -32602
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_a_binary_attachment_is_a_blob(bridge: Any) -> None:
    found = await bridge.read_resource("odoo://attachment/920003")
    assert (found.mimetype, found.text) == ("application/octet-stream", None)
    assert base64.b64decode(found.blob) == bytes(range(16))


# ---- the real process --------------------------------------------------------


async def _until(condition: Callable[[], Any]) -> None:
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen within 10 s")


class Process:
    """`python -m mcp_bridge` and the smallest MCP client for it."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.lines: list[bytes] = []
        self.stderr = b""
        self._last = 0
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._readers = [
            asyncio.ensure_future(self._read()),
            asyncio.ensure_future(self._read_errors()),
        ]

    async def _read(self) -> None:
        assert self.process.stdout
        while line := await self.process.stdout.readline():
            self.lines.append(line)
            message = json.loads(line)
            if (future := self._waiting.pop(message.get("id"), None)) and not future.done():
                future.set_result(message)

    async def _read_errors(self) -> None:
        assert self.process.stderr
        while chunk := await self.process.stderr.read(4096):
            self.stderr += chunk

    def send(self, method: str, params: dict[str, Any], number: int | None = None) -> None:
        assert self.process.stdin
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        message |= {"id": number} if number else {}
        self.process.stdin.write(json.dumps(message).encode() + b"\n")

    def start(self, method: str, **params: Any) -> tuple[int, Awaitable[dict[str, Any]]]:
        self._last += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[self._last] = future
        self.send(method, params, self._last)
        return self._last, asyncio.wait_for(future, 20)

    async def request(self, method: str, **params: Any) -> dict[str, Any]:
        return await self.start(method, **params)[1]

    async def tool(self, tool: str, /, **arguments: Any) -> dict[str, Any]:
        return (await self.request("tools/call", name=tool, arguments=arguments))["result"]

    async def initialize(self) -> dict[str, Any]:
        client = {"name": "test", "version": "1"}
        answer = await self.request(
            "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo=client
        )
        self.send("notifications/initialized", {})
        return answer["result"]

    async def end(self) -> int:
        assert self.process.stdin
        self.process.stdin.close()
        code = await asyncio.wait_for(self.process.wait(), 10)
        await asyncio.gather(*self._readers)
        return code


@asynccontextmanager
async def _started(env: dict[str, str]) -> AsyncIterator[Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_bridge",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={"PATH": os.environ["PATH"], "PYTHONPATH": str(PLUGIN_ROOT), **env},
        limit=64 * 1024 * 1024,
    )
    try:
        yield Process(process)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def test_the_log_names_the_type_of_an_error_only() -> None:
    try:
        raise KeyError(SECRET)
    except KeyError:
        error = sys.exc_info()
    for name in ("mcp.shared", "mcp_bridge.server"):
        record = logging.LogRecord(name, logging.ERROR, "x.py", 5, "failed", (), error)
        text = entrypoint._Discreet().format(record)
        assert "(KeyError)" in text
        assert SECRET not in text
        assert "Traceback" not in text


@pytest.mark.asyncio
async def test_the_backend_is_closed_when_the_server_ends(
    odoo: Odoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def broken() -> AsyncIterator[Any]:
        raise OSError
        yield

    monkeypatch.setattr(entrypoint.mcp.server.stdio, "stdio_server", broken)
    made = server.Bridge(_env(odoo.url))
    backend = made.backend()
    with pytest.raises(OSError):
        await entrypoint._run(made)
    assert backend._transport._http.is_closed


@pytest.mark.asyncio
async def test_a_round_trip_through_the_real_process(odoo: Odoo) -> None:
    async with _started(_env(odoo.url)) as bridge:
        hello = await bridge.initialize()
        assert hello["serverInfo"]["name"] == "odoo"
        assert {"tools", "resources"} <= hello["capabilities"].keys()
        listed = (await bridge.request("tools/list"))["result"]["tools"]
        assert [t["name"] for t in listed] == [t.name for t in tools.TOOLS]
        assert (await bridge.request("resources/list"))["result"]["resources"] == []
        templates = (await bridge.request("resources/templates/list"))["result"]
        assert len(templates["resourceTemplates"]) == 6
        assert odoo.requests == []

        case = _load("get_record__normal")
        read = await bridge.tool("get_record", model=TAG, record_id=910001, fields=["name"])
        assert read["structuredContent"]["record"] == {"id": 910001, "name": f"{NAME} tag"}
        assert read["structuredContent"].keys() == case["result"].keys()
        written = await bridge.tool("create_record", model=PARTNER, values={"name": "New"})
        assert written["structuredContent"]["record"] == {"id": 1, "display_name": "new"}
        assert len(odoo.sent("create")) == 1
        resource = await bridge.request("resources/read", uri="odoo://res.country/fields")
        assert resource["result"]["contents"] == _load("resource_fields__normal")["result"]
        unknown = await bridge.request("resources/read", uri="odoo://nothing")
        assert unknown["error"] == _load("resource__unknown_uri")["result"]
        pdf_text = await bridge.tool("read_attachment", attachment_id=920004)
        assert pdf_text["structuredContent"]["text"] == "oc8 contract pdf"
        assert await bridge.end() == 0
    assert bridge.stderr == b""


@pytest.mark.asyncio
async def test_oc8s_own_client_accepts_the_answers(odoo: Odoo) -> None:
    from oc8.agent.mcp_client import McpSession, McpToolError

    env = {"PYTHONPATH": str(PLUGIN_ROOT), **_env(odoo.url)}
    async with McpSession(sys.executable, ["-m", "mcp_bridge"], env) as session:
        assert len(session.tools) == len(tools.TOOLS)
        found = json.loads(
            await session.call(
                "search_records", {"model": COUNTRY, "limit": 1, "fields": ["display_name"]}
            )
        )
        assert found["total"] == 251
        assert "oc8 contract text" in await session.call(
            "read_attachment", {"attachment_id": 920001}
        )
        text = await session.read_resource("odoo://res.country/fields")
        assert text == _load("resource_fields__normal")["result"][0]["text"]
        with pytest.raises(McpToolError, match="Missing argument 'model'"):
            await session.call("search_records", {})


@pytest.mark.asyncio
async def test_four_calls_overlap(odoo: Odoo) -> None:
    async with _started(_env(odoo.url)) as bridge:
        await bridge.initialize()
        await bridge.tool("search_records", model=PARTNER, fields=["name"])
        odoo.peak = 0
        everyone = asyncio.Event()

        async def together(request: Request) -> Reply:
            if request.rpc[4] == "read":
                if sum(r.rpc[4] == "read" for r in waiting) < 4:
                    waiting.append(request)
                if len(waiting) == 4:
                    everyone.set()
                await asyncio.wait_for(everyone.wait(), 5)
            return odoo._execute(request)

        waiting: list[Request] = []
        odoo.execute = together
        calls = [
            bridge.tool("get_record", model=PARTNER, record_id=900001, fields=["name"])
            for _ in range(4)
        ]
        answers = await asyncio.gather(*calls)
        assert [a["isError"] for a in answers] == [False] * 4
        assert odoo.peak >= 4


@pytest.mark.asyncio
async def test_a_cancelled_call_ends_and_frees_its_slot(odoo: Odoo) -> None:
    async with _started(_env(odoo.url)) as bridge:
        await bridge.initialize()
        await bridge.tool("search_records", model=PARTNER, fields=["name"])
        stuck = 0
        never = asyncio.Event()

        async def hang(request: Request) -> Reply:
            nonlocal stuck
            stuck += 1
            await never.wait()
            return rpc(True)

        odoo.execute = hang
        arguments = {"model": PARTNER, "record_id": 900001, "fields": ["name"]}
        started = [
            bridge.start("tools/call", name="get_record", arguments=arguments)
            for _ in range(transport.MAX_REQUESTS)
        ]
        await _until(lambda: stuck == transport.MAX_REQUESTS)
        odoo.execute = odoo._execute
        number, waiting = bridge.start("tools/call", name="get_record", arguments=arguments)
        await asyncio.sleep(0.1)
        assert number in bridge._waiting  # every slot is taken
        bridge.send("notifications/cancelled", {"requestId": started[0][0]})
        assert (await waiting)["result"]["isError"] is False
        assert started[0][0] in bridge._waiting  # a cancelled call is not answered
        # Ends at once, although seven calls are still running.
        assert await bridge.end() == 0
        never.set()
        for _, answer in started:
            answer.close()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_it_starts_while_odoo_is_down_or_refuses_the_login(odoo: Odoo) -> None:
    async with _started(_env("http://127.0.0.1:9")) as bridge:
        await bridge.initialize()
        assert (await bridge.request("tools/list"))["result"]["tools"]
        answer = await bridge.tool("list_models")
        assert "Odoo is not reachable" in answer["content"][0]["text"]
        assert await bridge.end() == 0
    async with _started(_env(odoo.url, ODOO_API_KEY="wrong", ODOO_PASSWORD="wrong")) as bridge:
        await bridge.initialize()
        assert odoo.requests == []
        answer = await bridge.tool("list_models")
        assert "Odoo refused the login" in answer["content"][0]["text"]
    async with _started({}) as bridge:
        await bridge.initialize()
        answer = await bridge.tool("list_models")
        assert "The Odoo address is missing" in answer["content"][0]["text"]


@pytest.mark.parametrize("level", ["DEBUG", "nonsense"])
@pytest.mark.asyncio
async def test_the_output_is_clean_and_the_log_tells_no_secret(level: str, odoo: Odoo) -> None:
    async with _started(_env(odoo.url, OC8_MCP_LOG_LEVEL=level)) as bridge:
        assert bridge.process.stdin
        await bridge.initialize()
        # The SDK would quote both of these in its own log.
        bridge.process.stdin.write(f'{{"broken": "{SECRET}"\n'.encode())
        bridge.send("no/such/notification", {"text": SECRET})
        await bridge.tool("create_record", model=PARTNER, values={"name": SECRET})
        await bridge.tool("search_records", model=PARTNER, domain=[["name", "=", SECRET]])
        await bridge.tool("read_attachment", attachment_id=920004)
        await bridge.request("resources/read", uri=f"odoo://{SECRET}")
        odoo.drop_all()
        odoo.execute = lambda r: fault(1, f"Traceback\nValueError: {SECRET}")
        await bridge.tool("search_records", model=PARTNER, fields=["name"])
        assert await bridge.end() == 0
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in bridge.lines)
    log = bridge.stderr.decode()
    assert ("DEBUG" in log) is (level == "DEBUG")
    port = odoo.url.rpartition(":")[2]
    for secret in (SECRET, KEY, LOGIN, DB, "127.0.0.1", port, NAME):
        assert secret not in log
    assert "Traceback" not in log


@pytest.mark.asyncio
async def test_a_wrong_text_does_not_end_the_process_under_a_parallel_write(odoo: Odoo) -> None:
    async with _started(_env(odoo.url)) as bridge:
        await bridge.initialize()
        await bridge.tool("search_records", model=PARTNER, fields=["name"])
        arrived, may_answer = asyncio.Event(), asyncio.Event()

        async def slow(request: Request) -> Reply:
            if request.rpc[4] == "create":
                arrived.set()
                await may_answer.wait()
            return odoo._execute(request)

        odoo.execute = slow
        arguments = {"model": PARTNER, "values": {"name": "New"}}
        _, creating = bridge.start("tools/call", name="create_record", arguments=arguments)
        waiting = asyncio.ensure_future(creating)
        await asyncio.wait_for(arrived.wait(), 5)
        refused_one = await bridge.tool("search_records", model=PARTNER, domain='["\\ud800"]')
        assert refused_one["isError"] is True
        unknown = await bridge.tool("search_records", model=PARTNER, domain='["\\ud800x"]')
        assert unknown["isError"] is True
        may_answer.set()
        assert (await waiting)["result"]["structuredContent"]["success"] is True
        assert len(odoo.sent("create")) == 1
        assert await bridge.end() == 0


# ---- how oc8 reads a rate limit ----------------------------------------------


@pytest_asyncio.fixture
async def through_oc8(odoo: Odoo) -> AsyncIterator[Callable[..., Awaitable[str]]]:
    from oc8.agent import mcp_pool

    connection = uuid.uuid4()

    async def call(tool: str, **arguments: Any) -> str:
        return await mcp_pool.call(
            connection,
            command=sys.executable,
            args=["-m", "mcp_bridge"],
            env={"PYTHONPATH": str(PLUGIN_ROOT), **_env(odoo.url)},
            tool=tool,
            arguments=arguments,
            identity=mcp_pool.NOBODY,
            system="Odoo",
        )

    yield call
    await mcp_pool.close_all()


def _busy_after(odoo: Odoo, writes: int, reply: Reply) -> None:
    """Rename a few records to a word oc8 looks for, then fail."""
    for i in (1, 2, 3, 4):
        odoo.rows[PARTNER][i] = {"id": i, "name": "x", "display_name": "Throttle valve"}
    left = [writes]

    def execute(request: Request) -> Reply:
        if request.rpc[4] != "write":
            return odoo._execute(request)
        left[0] -= 1
        return rpc(True) if left[0] >= 0 else reply

    odoo.execute = execute


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "said"),
    [
        (Reply(429, b"", {"Retry-After": "7"}), "asked for a pause of 7 s"),
        (Reply(429, b""), "asked for a pause"),
        (fault(2, "Throttle valve is archived, try again later"), "valve is archived"),
        (fault(2, "HTTP 429 Too Many Requests: rate limit, rate-quota"), "Requests"),
    ],
    ids=["pause", "pause of unknown length", "a name", "a gateway"],
)
async def test_what_was_written_before_a_rate_limit_reaches_the_agent(
    odoo: Odoo, through_oc8: Any, reply: Reply, said: str
) -> None:
    from oc8.agent import mcp_pool
    from oc8.agent.mcp_client import McpToolError

    _busy_after(odoo, 2, reply)
    updates = [{"id": i, "values": {"name": "y"}} for i in (1, 2, 3, 4)]
    with pytest.raises(McpToolError) as caught:
        await through_oc8("update_records", model=PARTNER, updates=updates)
    assert not isinstance(caught.value, mcp_pool.McpThrottled)
    assert mcp_pool.throttle_signal(caught.value) is None
    text = str(caught.value).replace("\u00ad", "")
    assert said in text
    first = (
        "Only 2 of 4 res.partner records were updated. Updated: 1, 2. Not updated: 3. Not tried: 4"
    )
    assert first in text[:300]
    assert text.startswith('{"message": "Only 2 of 4')


@pytest.mark.asyncio
async def test_a_rate_limit_before_the_first_write_stays_one(odoo: Odoo, through_oc8: Any) -> None:
    from oc8.agent import mcp_pool

    _busy_after(odoo, 0, Reply(429, b"", {"Retry-After": "7"}))
    updates = [{"id": i, "values": {"name": "y"}} for i in (1, 2)]
    for arguments in ({"updates": updates}, {"record_ids": [1], "values": {"name": "y"}}):
        with pytest.raises(mcp_pool.McpThrottled, match="not carried out"):
            await through_oc8("update_records", model=PARTNER, **arguments)
    assert len(odoo.sent("write")) == 2
