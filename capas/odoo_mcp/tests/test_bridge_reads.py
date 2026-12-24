"""The read tools of oc8's own Odoo bridge.

`FakeOdoo` stands in for the connection layer. What Odoo answers is written
down here, in the form Odoo sends it; the expected results are the recorded
fixtures, or stated in the test.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path(__file__).resolve().parent / "fixtures" / "bridge_contract"


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path.insert(0, str(PLUGIN_ROOT))

from mcp_bridge import fields as fields_module  # noqa: E402
from mcp_bridge import reads  # noqa: E402
from mcp_bridge.errors import (  # noqa: E402
    OdooAccessDenied,
    OdooAnswerTooLarge,
    OdooError,
    OdooLoginRefused,
    OdooMethodDenied,
    OdooMethodMissing,
    OdooRateLimited,
    OdooRefused,
    OdooUnreachable,
)
from mcp_bridge.fields import default_fields  # noqa: E402

sys.path.remove(str(PLUGIN_ROOT))
_evict()

PARTNER, TAG, COUNTRY = "res.partner", "res.partner.category", "res.country"
CURRENCY, USERS, COMPANY = "res.currency", "res.users", "res.company"
READ_ONLY = {"read": True, "write": False, "create": True, "unlink": False}
EDITABLE = {"read": True, "write": True, "create": True, "unlink": False}


def f(kind: str, label: str = "", relation: str | None = None, **more: Any) -> dict[str, Any]:
    """One entry of `fields_get`. Odoo sends no `relation` for a plain field."""
    entry = {"type": kind, "string": label, "required": False, "readonly": False, "store": True}
    return entry | ({"relation": relation} if relation else {}) | more


COMPUTED = {"readonly": True, "store": False}
BOOKKEEPING = {
    "create_uid": f("many2one", "Created by", USERS, readonly=True),
    "create_date": f("datetime", "Created on", readonly=True),
    "write_uid": f("many2one", "Last Updated by", USERS, readonly=True),
    "write_date": f("datetime", "Last Updated on", readonly=True),
}
COMMON = {
    "id": f("integer", "ID", readonly=True),
    "display_name": f("char", "Display Name", **COMPUTED),
    **BOOKKEEPING,
}
COUNTRY_FIELDS = {
    **COMMON,
    "address_format": f("text", "Layout in Reports"),
    "address_view_id": f("many2one", "Input View", "ir.ui.view"),
    "code": f(
        "char",
        "Country Code",
        required=True,
        help="The ISO country code in two chars. \nYou can use this field for quick search.",
    ),
    "country_group_codes": f("json", "Country Group Codes", **COMPUTED),
    "country_group_ids": f("many2many", "Country Groups", "res.country.group"),
    "currency_id": f("many2one", "Currency", CURRENCY),
    "image_url": f("char", "Flag", **COMPUTED),
    "is_mercado_pago_supported_country": f(
        "boolean", "Is Mercado Pago Supported Country", **COMPUTED
    ),
    "is_stripe_supported_country": f("boolean", "Is Stripe Supported Country", **COMPUTED),
    "name": f("char", "Country Name", required=True),
    "name_position": f(
        "selection",
        "Customer Name Position",
        selection=[["before", "Before Address"], ["after", "After Address"]],
    ),
    "phone_code": f("integer", "Country Calling Code"),
    "state_ids": f("one2many", "States", "res.country.state"),
    "state_required": f("boolean", "State Required"),
    "vat_label": f("char", "Vat Label"),
    "zip_required": f("boolean", "Zip Required"),
}
TAG_FIELDS = {
    **COMMON,
    "name": f("char", "Name", required=True),
    "color": f("integer", "Color"),
    "parent_id": f("many2one", "Category", TAG),
    "child_ids": f("one2many", "Child Tags", TAG),
    "active": f("boolean", "Active"),
    "parent_path": f("char", "Parent Path"),
    "partner_ids": f("many2many", "Partners", PARTNER),
}
PARTNER_FIELDS = {
    **COMMON,
    "name": f("char", "Name"),
    "active": f("boolean", "Active"),
    "ref": f("char", "Reference"),
    "comment": f("html", "Notes"),
    "color": f("integer", "Color Index"),
    "email": f("char", "Email"),
    "phone": f("char", "Phone"),
    "city": f("char", "City"),
    "image_1920": f("binary", "Image"),
    "ocn_token": f("char", "OCN Token"),
    "autopost_bills": f("selection", "Auto-post bills", required=True),
    "group_on": f("selection", "Group on", required=True),
    "group_rfq": f("selection", "Group RFQ", required=True),
    "parent_id": f("many2one", "Related Company", PARTNER),
    "child_ids": f("one2many", "Contact", PARTNER),
    "category_id": f("many2many", "Tags", TAG),
    "country_id": f("many2one", "Country", COUNTRY),
    "user_id": f("many2one", "Salesperson", USERS),
    "task_properties": f(
        "properties",
        "Properties",
        definition_record="country_id",
        definition_record_field="task_definition",
    ),
    "peppol_eas": f("selection", "EAS", selection=[[str(n), f"Code {n}"] for n in range(90)]),
}
USER_FIELDS = {
    **COMMON,
    "name": f("char", "Name"),
    "login": f("char", "Login", required=True),
    "password": f("char", "Password", **COMPUTED),
    "partner_id": f("many2one", "Related Partner", PARTNER, required=True),
}

_NAME = "oc8 contract 20260101-000000"
_WHEN = "2026-01-15 12:00:00"
GERMANY = {
    "id": 57,
    "display_name": "Germany",
    "name": "Germany",
    "code": "DE",
    "currency_id": [125, "EUR"],
    "address_view_id": False,
    "name_position": "before",
    "phone_code": 49,
    "state_required": False,
    "vat_label": "VAT",
    "zip_required": True,
}
RECORDS: dict[str, dict[int, dict[str, Any]]] = {
    COUNTRY: {
        57: GERMANY,
        12: {"id": 12, "code": "AT"},
        43: {"id": 43, "code": "CH"},
        128: {"id": 128, "code": "LI"},
    },
    TAG: {
        910001: {
            "id": 910001,
            "display_name": f"{_NAME} tag",
            "name": f"{_NAME} tag",
            "color": 5,
            "parent_id": False,
            "child_ids": [],
            "active": True,
            "parent_path": "910001/",
            "partner_ids": [900001],
            "create_uid": [800001, "<create_uid>"],
            "create_date": _WHEN,
            "write_uid": [800001, "<write_uid>"],
            "write_date": _WHEN,
        }
    },
    PARTNER: {
        900001: {
            "id": 900001,
            "display_name": _NAME,
            "name": _NAME,
            "ref": False,
            "active": True,
            "comment": False,
            "email": False,
            "phone": False,
            "parent_id": False,
            "category_id": [910001],
            "child_ids": [900003, 900004],
            "image_1920": False,
        },
        900002: {"id": 900002, "name": f"{_NAME} archived", "active": False, "ref": False},
        900003: {
            "id": 900003,
            "display_name": f"{_NAME}, {_NAME} child 1",
            "name": f"{_NAME} child 1",
            "active": True,
            "ref": False,
            "comment": False,
            "category_id": [],
            "color": 0,
        },
        900004: {
            "id": 900004,
            "display_name": f"{_NAME}, {_NAME} child 2",
            "name": f"{_NAME} child 2",
            "active": True,
            "ref": False,
        },
    },
    USERS: {
        7: {
            "id": 7,
            "name": "Example User",
            "login": "user@example.com",
            "tz": "Europe/Brussels",
            "company_id": [1, "Example Company"],
            "company_ids": [1],
        }
    },
    COMPANY: {1: {"id": 1, "name": "Example Company"}, 2: {"id": 2, "name": "Second Company"}},
}


class FakeOdoo:
    """A `Backend`. A query is answered from `answers`, `read` and `fields_get`
    from tables. It fails the test when a model is used unchecked."""

    guards_related = False

    def __init__(self) -> None:
        self.fields: dict[str, dict[str, Any]] = {
            COUNTRY: COUNTRY_FIELDS,
            TAG: TAG_FIELDS,
            PARTNER: PARTNER_FIELDS,
            USERS: USER_FIELDS,
            CURRENCY: {**COMMON, "name": f("char", "Currency"), "symbol": f("char", "Symbol")},
            COMPANY: {**COMMON, "name": f("char", "Name")},
        }
        self.enabled = {
            "account.account": READ_ONLY,
            COUNTRY: EDITABLE,
            TAG: EDITABLE,
            PARTNER: EDITABLE,
            CURRENCY: EDITABLE,
            USERS: EDITABLE,
            COMPANY: EDITABLE,
        }
        self.off = {"ir.ui.menu"}
        self.records = {model: dict(rows) for model, rows in RECORDS.items()}
        self.answers: dict[str, Any] = {}
        self.listed: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, list[Any], dict[str, Any]]] = []
        self.checked: set[str] = set()
        self.cancelled: list[str] = []

    async def call(
        self, model: str, method: str, args: list[Any], kwargs: dict[str, Any], *, write: bool
    ) -> Any:
        assert write is False
        assert model in self.checked, f"{model}.{method} was called without an access check"
        self.calls.append((model, method, args, kwargs))
        answer = self.answers.get(method, getattr(self, f"_{method}", None))
        assert answer is not None, f"no answer defined for {method}"
        try:
            await asyncio.sleep(0)
            if callable(answer):
                answer = answer(model, args, kwargs)
                if asyncio.iscoroutine(answer):
                    answer = await answer
        except asyncio.CancelledError:
            await asyncio.sleep(0)  # cleaning up takes a moment, as on a socket
            self.cancelled.append(method)
            raise
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _fields_get(self, model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        names = kwargs.get("allfields") or list(self.fields[model])
        return {
            name: {k: v for k, v in entry.items() if k in kwargs["attributes"]}
            for name, entry in self.fields[model].items()
            if name in names
        }

    def _read(self, model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        ids, names = args
        rows = [self.records[model][i] for i in ids if i in self.records[model]]
        return [{k: v for k, v in row.items() if k == "id" or k in names} for row in rows]

    async def operations(self, model: str) -> dict[str, bool]:
        self.checked.add(model)
        if model in self.off:
            return dict.fromkeys(READ_ONLY, False)
        if model not in self.enabled:
            raise OdooRefused(f"Model '{model}' not found in Odoo instance.")
        return self.enabled[model]

    async def check_access(self, model: str, operation: str) -> None:
        if model in self.off:
            raise OdooAccessDenied(f"Access denied: Model '{model}' is not enabled for MCP access.")
        if not (await self.operations(model))[operation]:
            raise OdooAccessDenied(
                f"Access denied: Operation '{operation}' not allowed on model '{model}'"
            )

    async def models(self) -> list[dict[str, Any]]:
        return self.listed

    def models_note(self) -> str | None:
        return None

    async def user_id(self) -> int:
        return 7

    async def aclose(self) -> None: ...

    def sent(self, method: str) -> list[tuple[str, list[Any], dict[str, Any]]]:
        return [(m, a, k) for m, name, a, k in self.calls if name == method]


@pytest.fixture
def odoo() -> FakeOdoo:
    return FakeOdoo()


# ---- the recorded contract ---------------------------------------------------


def _odoo_error(text: str) -> dict[str, Any]:
    return {"search": OdooRefused(f"Odoo error: {text}"), "search_count": 0}


def _found(*ids: int, total: int | None = None) -> dict[str, Any]:
    return {"search": list(ids), "search_count": len(ids) if total is None else total}


def _groups(*groups: dict[str, Any]) -> dict[str, Any]:
    return {"formatted_read_group": list(groups)}


ALWAYS = [[1, "=", 1]]
EUR = {"currency_id": [125, "EUR"], "__extra_domain": [["currency_id", "=", 125]], "__count": 2}
CHF = {"currency_id": [4, "CHF"], "__extra_domain": [["currency_id", "=", 4]], "__count": 1}

#: What Odoo answers in each case. A case with {} must be refused before a
#: query is sent, or needs no query.
CASES: dict[str, dict[str, Any]] = {
    "search_records__all_fields": _found(910001),
    "search_records__archived_by_context": _found(900001, 900002, 900003, 900004),
    "search_records__archived_by_domain": _found(900002),
    "search_records__archived_left_out": _found(900001, 900003, 900004),
    "search_records__bad_domain_dangling_or": {},
    "search_records__bad_domain_operator": _odoo_error(
        "Invalid operator in condition ('code', 'resembles', 'DE')"
    ),
    "search_records__bad_domain_short_condition": {},
    "search_records__bad_order": _odoo_error(
        'Invalid "order" specified (code sideways). A valid "order" specification is a '
        "comma-separated list of valid field names (optionally followed by asc/desc for the "
        "direction)"
    ),
    "search_records__context_lang": _found(57),
    "search_records__context_unknown_key": {},
    "search_records__domain_as_text": _found(57),
    "search_records__domain_through_a_relation": _found(128, 43),
    "search_records__domain_with_or": _found(12, 43),
    "search_records__empty_result": _found(),
    "search_records__limit_negative": {},
    "search_records__limit_over_the_cap": _found(12, 57, 43),
    "search_records__limit_zero": _found(12, 57, 43),
    "search_records__model_not_allowed": {},
    "search_records__negative_offset": {},
    "search_records__normal": _found(57),
    "search_records__offset_over_the_cap": {},
    "search_records__offset_past_the_end": _found(total=3),
    "search_records__order_and_offset": _found(43, total=3),
    "search_records__unknown_field": {},
    "search_records__unknown_field_in_domain": {},
    "search_records__unknown_field_in_order": {},
    "search_records__unknown_model": {},
    "get_record__all_fields": {},
    "get_record__archived": {},
    "get_record__binary_field": {
        "read": lambda *_: [{"id": 900001, "name": _NAME, "image_1920": "70 bytes"}]
    },
    "get_record__binary_field_empty": {},
    "get_record__empty_values": {},
    "get_record__many_related": {},
    "get_record__missing_record": {},
    "get_record__model_not_allowed": {},
    "get_record__normal": {},
    "get_record__record_id_negative": {},
    "get_record__record_id_zero": {},
    "get_record__unknown_field": {},
    "get_record__unknown_model": {},
    "aggregate_records__bad_domain": {},
    "aggregate_records__bad_operator": {
        "formatted_read_group": OdooRefused(
            "Odoo error: Invalid aggregate method 'median' for 'phone_code:median'."
        )
    },
    "aggregate_records__by_month": _groups(
        {
            "create_date:month": ["2026-01-01 00:00:00", "January 2026"],
            "__extra_domain": [
                "&",
                ["create_date", ">=", "2026-01-01 00:00:00"],
                ["create_date", "<", "2026-02-01 00:00:00"],
            ],
            "__count": 3,
        }
    ),
    "aggregate_records__count_only": _groups({"__extra_domain": ALWAYS, "__count": 3}),
    "aggregate_records__empty_result": _groups(),
    "aggregate_records__empty_result_ungrouped": _groups({"__extra_domain": ALWAYS, "__count": 0}),
    "aggregate_records__grouped": _groups(EUR, CHF),
    "aggregate_records__many2many": _groups(
        {
            "category_id": [910001, f"{_NAME} tag"],
            "__extra_domain": [["category_id", "=", 910001]],
            "__count": 1,
        },
        {
            "category_id": False,
            "__extra_domain": [["category_id", "not any", []]],
            "__count": 2,
        },
    ),
    "aggregate_records__model_not_allowed": {},
    "aggregate_records__offset_past_the_end": _groups(),
    "aggregate_records__page_with_more": _groups(
        {"code": "CH", "__extra_domain": [["code", "=", "CH"]], "__count": 1},
        {"code": "DE", "__extra_domain": [["code", "=", "DE"]], "__count": 1},
    ),
    "aggregate_records__sum_with_order": _groups(
        {**EUR, "phone_code:sum": 92}, {**CHF, "phone_code:sum": 41}
    ),
    "aggregate_records__unknown_aggregate_field": {},
    "aggregate_records__unknown_groupby_field": {},
    "aggregate_records__unknown_model": {},
    "get_fields__all": {},
    "get_fields__attributes": {},
    "get_fields__default": {},
    "get_fields__model_not_allowed": {},
    "get_fields__named": {},
    "get_fields__only_unknown_field": {},
    "get_fields__unknown_attribute": {},
    "get_fields__unknown_field": {},
    "get_fields__unknown_model": {},
}

#: Cases whose result differs on purpose, or was shortened when recorded. Each
#: has a test of its own below, except the last.
OWN_TEST = {
    "search_records__default_fields": "our own rule picks the fields",
    "search_records__empty_fields_list": "our own rule picks the fields",
    "get_record__default_fields": "our own rule picks the fields",
    "get_record__default_fields_contact": "our own rule; the note names what was withheld",
    "get_record__all_fields_contact": "recorded with a few of its 231 fields",
    "get_fields__default_contact": "recorded with a few fields; our own rule leaves fewer out",
    "get_current_context__normal": "the text is in our own words",
    "list_models__normal": "takes the list from models()",
    "search_records__missing_model": "a missing argument never reaches the function; the server "
    "refuses it (Task 5), without the recorded validation dump",
}


def _case(name: str) -> dict[str, Any]:
    case = json.loads((CONTRACT / f"{name}.json").read_text(encoding="utf-8"))
    assert isinstance(case, dict)
    return case


async def _run(odoo: FakeOdoo, case: dict[str, Any]) -> Any:
    """The result, or the text of the error as the server will word it."""
    try:
        result = await getattr(reads, case["tool"])(odoo, **case["arguments"])
    except OdooError as exc:
        return f"Error executing tool {case['tool']}: {exc}"
    return json.loads(json.dumps(result))


def test_every_recorded_case_is_accounted_for() -> None:
    tools = (
        "search_records",
        "get_record",
        "aggregate_records",
        "list_models",
        "get_fields",
        "get_current_context",
    )
    recorded = {p.stem for p in CONTRACT.glob("*__*.json") if p.stem.split("__")[0] in tools}
    assert recorded == CASES.keys() | OWN_TEST.keys()
    assert not CASES.keys() & OWN_TEST.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CASES)
async def test_the_result_is_the_recorded_one(odoo: FakeOdoo, name: str) -> None:
    case = _case(name)
    odoo.answers = CASES[name]
    assert await _run(odoo, case) == case["result"]

    sent = [call for call in odoo.calls if call[1] != "fields_get"]
    assert _sorted(sent) == _sorted(_expected_calls(name, case))
    if case["tool"] == "get_fields" and not case["is_error"]:
        expected = [{"attributes": DEFINITION_ATTRIBUTES}]
        extra = {
            "get_fields__attributes": ["help", "store", "type"],
            "get_fields__unknown_attribute": ["no_such_attribute", "type"],
        }.get(name)
        if extra:
            expected.append({"allfields": ["code"], "attributes": extra})
        assert odoo.sent("fields_get") == [(COUNTRY, [], kwargs) for kwargs in expected]


DEFINITION_ATTRIBUTES = [
    "type",
    "string",
    "required",
    "readonly",
    "relation",
    "relation_field",
    "related",
    "selection",
    "store",
    "definition_record",
    "definition_record_field",
]
Call = tuple[str, str, list[Any], dict[str, Any]]


def _sorted(calls: list[Call]) -> list[str]:
    """Requests that run side by side have no order."""
    return sorted(json.dumps(call, sort_keys=True) for call in calls)


def _expected_calls(name: str, case: dict[str, Any]) -> list[Call]:
    """Every query a recorded case has to send, in full."""
    given, model = case["arguments"], case["arguments"].get("model")
    context = {"context": given["context"]} if given.get("context") else {}
    domain = given.get("domain") or []
    domain = json.loads(domain) if isinstance(domain, str) else domain
    paging = {"offset": given.get("offset", 0)}
    if "order" in given:
        paging["order"] = given["order"]
    names = {
        "search_records__all_fields": list(TAG_FIELDS),
        "get_record__all_fields": list(TAG_FIELDS),
    }.get(name, list(dict.fromkeys(["id", *(given.get("fields") or [])])))

    if case["tool"] == "search_records" and CASES[name]:
        # Nothing or 0 means 25, and 100 is the most.
        limit = {None: 25, 0: 25, 5000: 100}.get(given.get("limit"), given.get("limit"))
        calls: list[Call] = [
            (model, "search", [domain], {**paging, "limit": limit, **context}),
            (model, "search_count", [domain], context),
        ]
        if not case["is_error"] and case["result"]["records"]:
            ids = [record["id"] for record in case["result"]["records"]]
            calls.append((model, "read", [ids, names], context))
        return calls
    if case["tool"] == "aggregate_records" and CASES[name]:
        query = {
            "groupby": given.get("groupby", []),
            "aggregates": given.get("aggregates", ["__count"]),
            "limit": given.get("limit", 100) + 1,
        }
        return [(model, "formatted_read_group", [domain], {**paging, **query, **context})]
    if case["tool"] == "get_record" and (not case["is_error"] or name.endswith("missing_record")):
        if "image_1920" in names:
            context = {"context": {"bin_size": True}}
        calls = [(model, "read", [[given["record_id"]], names], context)]
        linked: dict[str, list[int]] = {}
        summaries = {} if case["is_error"] else case["result"]["related_summaries"] or {}
        for field, entries in summaries.items():
            relation = TAG if field == "category_id" else PARTNER
            linked.setdefault(relation, []).extend(entry["id"] for entry in entries)
        return calls + [(m, "read", [ids, ["display_name"]], {}) for m, ids in linked.items()]
    return []


@pytest.mark.asyncio
async def test_every_argument_reaches_odoo(odoo: FakeOdoo) -> None:
    context = {"lang": "de_DE", "tz": "Europe/Berlin", "active_test": False}
    odoo.answers = _found(900001) | _groups()
    domain = [["name", "=", "x"]]
    query = {"domain": json.dumps(domain), "order": "name desc", "offset": 7, "context": context}
    await reads.search_records(odoo, PARTNER, fields=["name"], limit=3, **query)
    await reads.aggregate_records(
        odoo, PARTNER, groupby=["name", "active"], aggregates=["color:max"], limit=3, **query
    )
    await reads.get_record(odoo, PARTNER, 900001, fields=["category_id"], context=context)
    same = {"order": "name desc", "offset": 7, "context": context}
    grouping = {"groupby": ["name", "active"], "aggregates": ["color:max"], "limit": 4}
    expected: list[Call] = [
        (PARTNER, "search", [domain], {**same, "limit": 3}),
        (PARTNER, "search_count", [domain], {"context": context}),
        (PARTNER, "read", [[900001], ["id", "name"]], {"context": context}),
        (PARTNER, "formatted_read_group", [domain], {**same, **grouping}),
        (PARTNER, "read", [[900001], ["id", "category_id"]], {"context": context}),
        (TAG, "read", [[910001], ["display_name"]], {"context": context}),
    ]
    assert _sorted([c for c in odoo.calls if c[1] != "fields_get"]) == _sorted(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["default_fields", "empty_fields_list"])
async def test_search_without_fields_has_the_recorded_structure(odoo: FakeOdoo, name: str) -> None:
    case = _case(f"search_records__{name}")
    odoo.answers = _found(57)
    result = await _run(odoo, case)
    (record,) = result.pop("records")
    (recorded,) = case["result"].pop("records")
    assert result == case["result"]
    assert record == {name: recorded[name] for name in record}
    assert list(record) == [
        "id",
        "display_name",
        "name",
        "code",
        "currency_id",
        "address_view_id",
        "name_position",
        "phone_code",
        "state_required",
        "vat_label",
        "zip_required",
    ]


@pytest.mark.asyncio
async def test_get_record_without_fields_has_the_recorded_structure(odoo: FakeOdoo) -> None:
    case = _case("get_record__default_fields")
    result = await _run(odoo, case)
    record, recorded = result["record"], case["result"]["record"]
    assert set(record) == {*recorded, "child_ids"}  # an empty list here
    assert {name: record[name] for name in recorded} == recorded
    assert result["metadata"] == {**case["result"]["metadata"], "fields_returned": 8}
    assert (result["related_summaries"], result["skipped_fields"]) == (None, None)


@pytest.mark.asyncio
async def test_a_contact_without_fields_says_what_is_missing(odoo: FakeOdoo) -> None:
    case = _case("get_record__default_fields_contact")
    result = await _run(odoo, case)
    assert {"category_id", "child_ids"} <= result["record"].keys()
    assert "ocn_token" not in result["record"]
    recorded = case["result"]["metadata"]
    metadata = result["metadata"]
    assert metadata.keys() == recorded.keys()
    assert metadata["field_selection_method"] == "smart_defaults"
    assert metadata["fields_returned"] == len(result["record"])
    assert metadata["total_fields_available"] == len(PARTNER_FIELDS)
    assert metadata["note"].startswith(recorded["note"])
    assert "withheld: ocn_token " in metadata["note"]


@pytest.mark.asyncio
async def test_all_fields_of_a_contact_match_the_recorded_part(odoo: FakeOdoo) -> None:
    case = _case("get_record__all_fields_contact")
    more = {f"x_{n}": f("char") for n in range(231 - len(PARTNER_FIELDS))}
    odoo.fields[PARTNER] = {**PARTNER_FIELDS, **more}
    contact = dict.fromkeys(odoo.fields[PARTNER], False) | RECORDS[PARTNER][900001]
    odoo.records[PARTNER][900001] = contact
    result = await _run(odoo, case)
    recorded = case["result"]
    assert {name: result["record"][name] for name in recorded["record"]} == recorded["record"]
    assert {k: v for k, v in result.items() if k != "record"} == {
        k: v for k, v in recorded.items() if k != "record"
    }


@pytest.mark.asyncio
async def test_get_fields_of_a_wide_model_matches_the_recorded_structure(odoo: FakeOdoo) -> None:
    case = _case("get_fields__default_contact")
    recorded = case["result"]
    plain = {f"x_{n:03}": f("char") for n in range(100)}
    computed = {f"y_{n:03}": f("char", **COMPUTED) for n in range(50)}
    odoo.fields[PARTNER] = {**PARTNER_FIELDS, **plain, **computed}
    result = await _run(odoo, case)
    shown = {entry["name"]: entry for entry in result["fields"]}
    assert list(shown) == sorted(shown)
    for entry in recorded["fields"]:
        assert shown[entry["name"]].keys() == entry.keys()
        if entry["name"] != "peppol_eas":
            assert shown[entry["name"]] == entry
    assert len(shown["peppol_eas"]["selection"]) == 20
    assert shown["peppol_eas"]["selection_more"] == 70
    every = len(odoo.fields[PARTNER])
    assert result["total"] == len(shown) == every - 50 - 4
    assert result["omitted"] == 54
    assert result["note"] == recorded["note"].replace(
        "Showing 102 of 231", f"Showing {every - 54} of {every}"
    )


@pytest.mark.asyncio
async def test_the_current_context_has_the_recorded_values(odoo: FakeOdoo) -> None:
    case = _case("get_current_context__normal")
    result = await _run(odoo, case)
    text = result.pop("text")
    recorded = {k: v for k, v in case["result"].items() if k != "text"}
    assert result == recorded
    asked = ["name", "login", "tz", "company_id", "company_ids"]
    assert odoo.calls == [(USERS, "read", [[7], asked], {})]
    for value in ("Example User", "user@example.com", "Europe/Brussels", "Example Company", "UTC"):
        assert value in text


@pytest.mark.asyncio
async def test_the_model_list_is_the_recorded_one(odoo: FakeOdoo) -> None:
    case = _case("list_models__normal")
    odoo.listed = [
        {"model": "account.account", "name": "Account"},
        {"model": COUNTRY, "name": "Country"},
        {"model": TAG, "name": "Partner Tags"},
        {"model": PARTNER, "name": "Contact"},
    ]
    assert await _run(odoo, case) == case["result"]
    assert odoo.calls == []
    assert odoo.checked == {"account.account", COUNTRY, TAG, PARTNER}


# ---- search: order, total, concurrency ---------------------------------------


@pytest.mark.asyncio
async def test_the_order_of_the_search_is_kept_and_nothing_is_invented(odoo: FakeOdoo) -> None:
    odoo.answers = {
        "search": [43, 57, 999, 12],
        "search_count": 4,
        "read": [{"id": 12, "code": "AT"}, {"id": 57, "code": "DE"}, {"id": 43, "code": "CH"}],
    }
    result = await reads.search_records(odoo, COUNTRY, fields=["code"])
    assert [r["id"] for r in result["records"]] == [43, 57, 12]
    assert result["total"] == 4
    assert result["note"] == "1 record(s) of this page could not be read."


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[], [57], [57, 43]])
async def test_total_is_never_inferred(odoo: FakeOdoo, ids: list[int]) -> None:
    """A short page is no proof: some models filter after the limit."""
    odoo.answers = {"search": ids, "search_count": 3141}
    result = await reads.search_records(odoo, COUNTRY, fields=["code"], limit=50)
    assert result["total"] == 3141
    assert len(odoo.sent("search_count")) == 1


@pytest.mark.asyncio
async def test_search_and_read_stay_separate_requests(odoo: FakeOdoo) -> None:
    odoo.answers = _found(57)
    await reads.search_records(odoo, COUNTRY, fields=["code"], context={"lang": "de_DE"})
    methods = [name for _, name, _, _ in odoo.calls if name != "fields_get"]
    assert sorted(methods) == ["read", "search", "search_count"]
    for method in methods:
        assert odoo.sent(method)[0][2]["context"] == {"lang": "de_DE"}


@pytest.mark.asyncio
async def test_count_runs_beside_the_page(odoo: FakeOdoo) -> None:
    """The count answers only after the page was read, which also shows that
    the page does not wait for it."""
    counting, page_read = asyncio.Event(), asyncio.Event()

    async def search(*_: Any) -> list[int]:
        await asyncio.wait_for(counting.wait(), 5)
        return [57]

    async def count(*_: Any) -> int:
        counting.set()
        await asyncio.wait_for(page_read.wait(), 5)
        return 1

    def read(*_: Any) -> list[dict[str, Any]]:
        page_read.set()
        return [{"id": 57, "code": "DE"}]

    odoo.answers = {"search": search, "search_count": count, "read": read}
    result = await reads.search_records(odoo, COUNTRY, fields=["code"])
    assert result["records"] == [{"id": 57, "code": "DE"}]


async def _forever(*_: Any) -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "hanging"), [("search", "search_count"), ("search_count", "search")]
)
async def test_a_failing_request_ends_its_sibling(
    odoo: FakeOdoo, failing: str, hanging: str
) -> None:
    odoo.answers = {failing: OdooRateLimited(3), hanging: _forever}
    with pytest.raises(OdooRateLimited):
        await asyncio.wait_for(reads.search_records(odoo, COUNTRY, fields=["code"]), 5)
    assert odoo.cancelled == [hanging]


@pytest.mark.asyncio
async def test_a_cancelled_search_leaves_nothing_running(odoo: FakeOdoo) -> None:
    odoo.answers = {"search": _forever, "search_count": _forever}
    task = asyncio.create_task(reads.search_records(odoo, COUNTRY, fields=["code"]))
    await asyncio.sleep(0.05)
    assert len(odoo.calls) == 3
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(odoo.cancelled) == ["search", "search_count"]


@pytest.mark.asyncio
async def test_a_search_cut_to_100_records_says_so(odoo: FakeOdoo) -> None:
    odoo.answers = {"search": [57], "search_count": 250}
    result = await reads.search_records(odoo, COUNTRY, fields=["code"], limit=500, offset=50)
    assert (result["limit"], odoo.sent("search")[0][2]["limit"]) == (100, 100)
    assert result["note"] == (
        "limit was cut to 100, the most per call, and 250 records match. "
        "Use offset=150 for the next ones."
    )
    # Asked for 100 and got 100: nothing was cut.
    result = await reads.search_records(odoo, COUNTRY, fields=["code"], limit=100)
    assert result["note"] is None


@pytest.mark.asyncio
async def test_the_largest_offset_grows_with_the_page(odoo: FakeOdoo) -> None:
    odoo.answers = _found(total=5)
    await reads.search_records(odoo, COUNTRY, fields=["code"], limit=100, offset=1_000_000)
    with pytest.raises(OdooRefused, match="exceeds the maximum of 1000000 for limit 100"):
        await reads.search_records(odoo, COUNTRY, limit=100, offset=1_000_001)


# ---- paths through other models ----------------------------------------------

HIDDEN_PATHS: dict[str, dict[str, Any]] = {
    "dotted": {"domain": [["user_id.login", "=", "x"]]},
    "after an open model": {"domain": [["parent_id.user_id.login", "=", "x"]]},
    "id of the link": {"domain": [["user_id.id", "=", 5]]},
    "behind an or": {"domain": ["|", ["name", "=", "x"], ["user_id.login", "=", "x"]]},
    "as text": {"domain": '[["user_id.login", "=", "x"]]'},
    "any": {"domain": [["user_id", "any", [["login", "=", "x"]]]]},
    "any, empty": {"domain": [["user_id", "any", []]]},
    "not any": {"domain": [["user_id", "not any", [["login", "=", "x"]]]]},
    "ANY": {"domain": [["user_id", "ANY", [["login", "=", "x"]]]]},
    "any in any": {"domain": [["child_ids", "any", [["user_id", "any", [["id", ">", 0]]]]]]},
    "dotted in any": {"domain": [["child_ids", "any", [["user_id.login", "=", "x"]]]]},
    "any after a dot": {"domain": [["parent_id.user_id", "any", [["id", ">", 0]]]]},
    "date part": {"domain": [["user_id.create_date.month_number", "=", 1]]},
    "text looked up by name": {"domain": [["user_id", "ilike", "admin"]]},
    "text in a list": {"domain": [["user_id", "in", [5, "admin"]]]},
    "number in ilike": {"domain": [["user_id", "ilike", 12]]},
    "number in NOT ILIKE": {"domain": [["user_id", "NOT ILIKE", 4.5]]},
    "number in like after a dot": {"domain": [["parent_id.user_id", "ilike", 12]]},
    "number in =like": {"domain": [["user_id", "=like", 1]]},
    "number in =ilike": {"domain": [["user_id", "=ilike", 1]]},
    "false in not like": {"domain": [["user_id", "not like", False]]},
    "equals a text": {"domain": [["user_id", "=", "admin"]]},
    "equals an empty text": {"domain": [["user_id", "!=", ""]]},
    "equals true": {"domain": [["user_id", "=", True]]},
    "equals a fraction": {"domain": [["user_id", "=", 5.5]]},
    "=? with a text": {"domain": [["user_id", "=?", "admin"]]},
    "true in a list": {"domain": [["user_id", "not in", [5, True]]]},
    "less than": {"domain": [["user_id", "<", 5]]},
    "at least": {"domain": [["user_id", ">=", 5]]},
    "an operator nobody knows": {"domain": [["user_id", "resembles", 5]]},
    "hierarchy": {"domain": [["user_id", "child_of", 5]]},
    "order": {"order": "name, user_id.login desc"},
    "groupby": {"groupby": ["user_id.login"]},
    "groupby date": {"groupby": ["user_id.create_date:month"]},
    "aggregate": {"aggregates": ["user_id.id:max"]},
    "aggregate order": {"groupby": ["name"], "order": "__count desc, user_id.login"},
    "aggregate domain": {"groupby": ["name"], "domain": [["user_id.login", "=", "x"]]},
    "groupby to-many": {"groupby": ["watcher_ids"]},
    "groupby to-many after a dot": {"groupby": ["parent_id.watcher_ids"]},
    "groupby one2many": {"groupby": ["login_ids"]},
    "property": {"domain": [["task_properties.owner", "=", 5]]},
}


def _tool(arguments: dict[str, Any]) -> Callable[..., Any]:
    grouping = {"groupby", "aggregates"} & arguments.keys()
    return reads.aggregate_records if grouping else reads.search_records


def _with_properties(odoo: FakeOdoo) -> None:
    """Contacts carry properties their country defines, and lists of users."""
    odoo.fields[PARTNER] = {
        **PARTNER_FIELDS,
        "watcher_ids": f("many2many", "Watchers", USERS),
        "login_ids": f("one2many", "Logins", USERS),
    }
    odoo.fields[COUNTRY] = {**COUNTRY_FIELDS, "task_definition": f("properties_definition")}
    odoo.records[COUNTRY] = {
        57: {
            "id": 57,
            "task_definition": [
                {"name": "owner", "type": "many2one", "comodel": USERS, "string": "Owner"},
                {"name": "size", "type": "integer", "string": "Size"},
            ],
        },
        58: {"id": 58, "task_definition": False},
    }
    odoo.answers["search"] = lambda model, args, _: [57, 58] if model == COUNTRY else []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", HIDDEN_PATHS)
async def test_a_path_through_a_closed_model_is_refused(odoo: FakeOdoo, name: str) -> None:
    _with_properties(odoo)
    odoo.off.add(USERS)
    arguments = HIDDEN_PATHS[name]
    with pytest.raises(OdooAccessDenied, match=r"Model 'res\.users' is not enabled"):
        await _tool(arguments)(odoo, PARTNER, **arguments)
    assert not [c for c in odoo.calls if c[0] == PARTNER and c[1] != "fields_get"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", HIDDEN_PATHS)
async def test_the_same_path_works_when_the_model_is_open(odoo: FakeOdoo, name: str) -> None:
    _with_properties(odoo)
    odoo.answers |= {"search_count": 0, "formatted_read_group": []}
    arguments = HIDDEN_PATHS[name]
    await _tool(arguments)(odoo, PARTNER, **arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"domain": [["user_id", "=", 5]]},
        {"domain": [["user_id", "in", [5, 6]]]},
        {"domain": [["user_id", "!=", False]]},
        {"domain": [["user_id", "NOT IN", [5, False, None]]]},
        {"domain": [["user_id", "in", []]]},
        {"domain": [["user_id", "=?", None]]},
        {"domain": [["watcher_ids", "=", 5]]},
        {"aggregates": ["watcher_ids:count_distinct", "user_id:count"]},
        {"domain": [[1, "=", 1], ["create_date.month_number", "=", 3]]},
        {"domain": [["task_properties.size", ">", 3]]},
        {"order": "user_id desc nulls last, create_date"},
        {"groupby": ["user_id", "create_date:month"], "order": "create_date:month desc"},
    ],
)
async def test_a_link_alone_does_not_go_through_the_model(
    odoo: FakeOdoo, arguments: dict[str, Any]
) -> None:
    """Its id and name are part of the record itself."""
    _with_properties(odoo)
    odoo.off.add(USERS)
    odoo.answers |= {"search_count": 0, "formatted_read_group": []}
    await _tool(arguments)(odoo, PARTNER, **arguments)


UNKNOWN_PATHS: list[tuple[dict[str, Any], str]] = [
    ({"domain": [["country_id.nope", "=", 1]]}, "Invalid field 'res.country.nope' in request"),
    ({"domain": [["child_ids", "any", [["nope", "=", 1]]]]}, "Invalid field 'res.partner.nope'"),
    ({"domain": [["name.nope", "=", 1]]}, "Invalid field 'res.partner.name.nope' in request"),
    ({"domain": [["create_date.nope", "=", 1]]}, "Invalid field 'res.partner.create_date.nope'"),
    ({"domain": [["create_date:month", "=", 1]]}, "Invalid field create_date:month at domain[0]"),
    ({"domain": [["task_properties.nope", "=", 1]]}, "'res.partner.task_properties.nope'"),
    ({"domain": [["task_properties.owner.login", "=", 1]]}, "task_properties.owner.login"),
    ({"domain": [["name", "any", []]]}, "does not link to records"),
    ({"domain": [["user_id", "any", '[["login","=","x"]]']]}, "takes a domain, a list"),
    ({"domain": [["user_id", "in", [["login", "=", "x"]]]]}, "Use 'any' for conditions"),
    ({"domain": [["user_id", "any!", [["login", "=", "x"]]]]}, "Use 'any' for conditions"),
    ({"domain": '[["name", "="'}, "Invalid domain: write it as a list"),
    ({"domain": ["name", "=", "x"]}, "Invalid domain condition name at domain[0]"),
    ({"order": "country_id.nope"}, "Invalid field 'country_id.nope' in request"),
    ({"order": "name user_id.login"}, 'Invalid "order" specified'),
    ({"order": '"name"'}, 'Invalid "order" specified'),
    ({"groupby": ["country_id.nope:month"]}, "Invalid field 'country_id.nope' in request"),
    ({"groupby": ["name, user_id"]}, "Invalid field name, user_id in request"),
    ({"aggregates": ["nope:sum"]}, "Invalid field 'nope' in request"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("arguments", "message"), UNKNOWN_PATHS)
async def test_a_path_that_cannot_be_followed_is_not_passed_on(
    odoo: FakeOdoo, arguments: dict[str, Any], message: str
) -> None:
    _with_properties(odoo)
    with pytest.raises(OdooRefused) as caught:
        await _tool(arguments)(odoo, PARTNER, **arguments)
    assert message in str(caught.value)
    assert not [c for c in odoo.calls if c[0] == PARTNER and c[1] != "fields_get"]


@pytest.mark.asyncio
async def test_a_domain_nested_without_end_is_refused(odoo: FakeOdoo) -> None:
    domain: list[Any] = [["name", "=", "x"]]
    for _ in range(200):
        domain = [["child_ids", "any", domain]]
    with pytest.raises(OdooRefused, match="inside each other"):
        await reads.search_records(odoo, PARTNER, domain=domain)
    with pytest.raises(OdooRefused, match="Invalid domain"):
        await reads.search_records(odoo, PARTNER, domain="[" * 200_000)


# ---- fields ------------------------------------------------------------------


def test_default_fields_follow_the_rule() -> None:
    assert default_fields(PARTNER_FIELDS) == [
        "id",
        "display_name",
        "autopost_bills",
        "group_on",
        "group_rfq",
        "name",
        "active",
        "ref",
        "email",
        "phone",
        "parent_id",
        "child_ids",
        "category_id",
        "user_id",
        "city",
    ]


def test_default_fields_are_at_most_15_and_no_file_html_or_secret() -> None:
    unwanted = {
        "a_file": f("binary", required=True),
        "a_body": f("html", required=True),
        "api_key": f("char", required=True),
    }
    many = {f"x_{n:02}": f("char", required=True) for n in range(40)}
    chosen = default_fields({**COMMON, **unwanted, **many})
    assert chosen == ["id", "display_name", *(f"x_{n:02}" for n in range(13))]
    assert default_fields({}) == []


SECRET = {
    "password": f("char"),
    "new_password": f("char"),
    "x_smtp_pass": f("char"),
    "signup_token": f("char"),
    "api_key": f("char"),
    "client_secret": f("text"),
    "pin": f("char"),
    "totp_secret": f("char"),
    "x_studio_char_1": f("char", "Portal Password"),
    "x_studio_char_2": f("char", "Kennwort"),
    "x_certificate_private_key": f("binary"),
    "adyen_hmac_key": f("char", "HMAC Key"),
    "authorize_transaction_key": f("char", "API Transaction Key"),
    "authorize_signature_key": f("char", "API Signature Key"),
    "x_webhook_url": f("char", "Webhook"),
    "x_license_key": f("char"),
    "x_licence_keys": f("text"),
    "x_merchant_key": f("char"),
    "x_shared_key2": f("char"),
    "x_studio_char_3": f("char", "Signature Key"),
    "aps_sha_request": f("char", "APS SHA Request Phrase"),
    "aps_access_code": f("char", "APS Access Code"),
}
HARMLESS = {
    "signup_type": f("char", "Signup Token Type"),
    "x_secretary": f("char", "Secretary"),
    "x_shipping": f("char", "Shipping"),
    "x_compass": f("char", "Compass"),
    "has_password": f("boolean", "Has Password"),
    "max_tokens": f("integer", "Tokens"),
    "signature": f("binary", "Signature"),
    "signature_date": f("char", "Signature Date"),
    "signed_by": f("char", "Signed By"),
    "x_signature_keyword": f("char", "Signature Keyword"),
    "transaction_id": f("char", "Transaction"),
    "license_plate": f("char", "License Plate"),
    "x_key_account": f("char", "Key Account"),
}


@pytest.mark.asyncio
async def test_password_like_fields_are_left_out_of_default_and_all(odoo: FakeOdoo) -> None:
    odoo.fields[COUNTRY] = {**COMMON, **SECRET, **HARMLESS}
    row = {"id": 1, **{name: "value" for name in odoo.fields[COUNTRY] if name != "id"}}
    odoo.records[COUNTRY] = {1: row}
    odoo.answers = {"search": [1], "search_count": 1}
    for fields in (None, [], ["__all__"]):
        found = await reads.search_records(odoo, COUNTRY, fields=fields)
        got = await reads.get_record(odoo, COUNTRY, 1, fields=fields)
        for record in (found["records"][0], got["record"]):
            assert not record.keys() & SECRET.keys()
            if fields:  # the default has room for 15 only
                assert HARMLESS.keys() <= record.keys()
        for note in (found["note"], got["metadata"]["note"]):
            assert f"withheld: {', '.join(sorted(SECRET))} —" in note
    for _, args, _ in odoo.sent("read"):
        assert not set(args[1]) & SECRET.keys()  # not even asked for


@pytest.mark.asyncio
async def test_a_password_like_field_asked_for_by_name_is_returned(odoo: FakeOdoo) -> None:
    odoo.records[PARTNER][900001]["ocn_token"] = "abc"
    result = await reads.get_record(odoo, PARTNER, 900001, fields=["ocn_token"])
    assert result["record"] == {"id": 900001, "ocn_token": "abc"}
    assert result["metadata"] is None
    result = await reads.get_record(odoo, PARTNER, 900001, fields=["__all__", "ocn_token"])
    assert result["record"]["ocn_token"] == "abc"
    assert result["metadata"] is None


@pytest.mark.asyncio
async def test_metadata_is_kept_for_300s_and_never_shared(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 1000.0
    monkeypatch.setattr(fields_module, "_now", lambda: now)
    odoo.answers = _found(57)
    for _ in range(2):
        await reads.search_records(odoo, COUNTRY, fields=["code"])
    assert len(odoo.sent("fields_get")) == 1
    now += 299
    await reads.search_records(odoo, COUNTRY, fields=["code"])
    assert len(odoo.sent("fields_get")) == 1
    now += 1
    await reads.search_records(odoo, COUNTRY, fields=["code"])
    assert len(odoo.sent("fields_get")) == 2

    # Another login, which may not see the field.
    other = FakeOdoo()
    other.fields[COUNTRY] = {k: v for k, v in COUNTRY_FIELDS.items() if k != "code"}
    with pytest.raises(OdooRefused, match="Invalid field 'code'"):
        await reads.search_records(other, COUNTRY, fields=["code"])


@pytest.mark.asyncio
async def test_the_metadata_cache_is_bounded(odoo: FakeOdoo) -> None:
    for n in range(fields_module.MAX_CACHED_MODELS + 5):
        odoo.fields[f"x.m{n}"], odoo.enabled[f"x.m{n}"] = COMMON, EDITABLE
        await reads.get_fields(odoo, f"x.m{n}")
    assert len(fields_module._cache[odoo]) == fields_module.MAX_CACHED_MODELS
    before = len(odoo.sent("fields_get"))
    await reads.get_fields(odoo, f"x.m{n}")
    assert len(odoo.sent("fields_get")) == before


# ---- values and records ------------------------------------------------------


@pytest.mark.asyncio
async def test_what_json_cannot_hold_is_converted(odoo: FakeOdoo) -> None:
    zone = dt.timezone(dt.timedelta(hours=2))
    odoo.fields[COUNTRY] = {
        **COMMON,
        "x_time": f("datetime"),
        "x_zoned": f("datetime"),
        "x_none": f("datetime"),
        "x_day": f("date"),
        "x_note": f("char"),
        "x_json": f("json"),
        "x_file": f("binary"),
    }
    odoo.records[COUNTRY] = {
        1: {
            "id": 1,
            "x_time": dt.datetime(2026, 1, 15, 12, 0),
            "x_zoned": dt.datetime(2026, 1, 15, 12, 0, tzinfo=zone),
            "x_none": False,
            "x_day": "2026-01-15",
            "x_note": "2026-01-15 12:00:00",
            "x_json": {"a": [b"\xff", dt.date(2026, 1, 2)]},
            "x_file": b"\x00\x01",
        }
    }
    result = await reads.get_record(odoo, COUNTRY, 1, fields=["__all__"])
    assert json.loads(json.dumps(result["record"])) == {
        "id": 1,
        "x_time": "2026-01-15T12:00:00+00:00",
        "x_zoned": "2026-01-15T10:00:00+00:00",
        "x_none": False,
        "x_day": "2026-01-15",
        "x_note": "2026-01-15 12:00:00",
        "x_json": {"a": ["/w==", "2026-01-02"]},
        "x_file": "odoo://res.country/record/1/x_file",
    }
    assert odoo.sent("read")[0][2]["context"] == {"bin_size": True}

    odoo.answers = _groups({"create_date:max": dt.datetime(2026, 1, 15, 12, 0), "x": b"\xff"})
    groups = await reads.aggregate_records(odoo, COUNTRY, aggregates=["create_date:max"])
    assert groups["groups"] == [{"create_date:max": "2026-01-15 12:00:00", "x": "/w=="}]


@pytest.mark.asyncio
async def test_a_field_odoo_cannot_read_is_skipped_unless_it_was_named(odoo: FakeOdoo) -> None:
    refusal = OdooAccessDenied("You are not allowed to access 'Payslip'.")

    def read(model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        return (
            refusal
            if {"vat_label", "phone_code"} & set(args[1])
            else odoo._read(model, args, kwargs)
        )

    odoo.answers = {"read": read, "search": [57], "search_count": 1}
    record = await reads.get_record(odoo, COUNTRY, 57)
    assert sorted(record["skipped_fields"]) == ["phone_code", "vat_label"]
    assert record["record"] == {
        k: v for k, v in GERMANY.items() if k not in ("phone_code", "vat_label")
    }
    assert record["metadata"]["fields_returned"] == 9
    assert "Payslip" in record["metadata"]["note"]
    found = await reads.search_records(odoo, COUNTRY)
    assert found["skipped_fields"] == record["skipped_fields"]
    assert "Payslip" in found["note"]
    assert found["records"] == [record["record"]]
    with pytest.raises(OdooAccessDenied, match="Payslip"):
        await reads.get_record(odoo, COUNTRY, 57, fields=["name", "vat_label"])


@pytest.mark.asyncio
async def test_looking_for_unreadable_fields_has_an_end(odoo: FakeOdoo) -> None:
    odoo.fields[COUNTRY] = {**COMMON, **{f"x_{n}": f("char") for n in range(300)}}

    refusal = OdooRefused("Odoo error: no")

    def read(model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        bad = any(name.startswith("x_") and int(name[2:]) % 20 == 0 for name in args[1])
        return refusal if bad else [{**dict.fromkeys(args[1], 1), "id": 57}]

    odoo.answers = {"read": read}
    result = await reads.get_record(odoo, COUNTRY, 57, fields=["__all__"])
    assert len(odoo.sent("read")) <= reads.MAX_SPLIT_READS + 3
    failing = {f"x_{n}" for n in range(0, 300, 20)}
    skipped, note = set(result["skipped_fields"] or []), result["metadata"]["note"]
    assert skipped < failing  # only what Odoo refused by itself
    untried = odoo.fields[COUNTRY].keys() - result["record"].keys() - skipped
    assert failing - skipped <= untried
    assert f"{len(untried)} field(s) were not tried one by one" in note
    listed = note.split("not tried one by one", 1)[1]
    assert all(f"{name}," in listed or f"{name}." in listed for name in untried)
    assert "Odoo error: no" in note

    # When no field at all can be read, the reason is the answer.
    odoo.answers = {"read": lambda _, args, __: [{"id": 57}] if args[1] == ["id"] else refusal}
    odoo.calls.clear()
    with pytest.raises(OdooRefused, match="Odoo error: no"):
        await reads.get_record(odoo, COUNTRY, 57, fields=["__all__"])
    assert len(odoo.sent("read")) <= reads.MAX_SPLIT_READS + 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OdooRefused("Odoo error: record rule"),
        OdooAnswerTooLarge("too large"),
        OdooRateLimited(),
        OdooUnreachable(),
    ],
)
async def test_a_read_that_fails_as_a_whole_is_not_taken_apart(
    odoo: FakeOdoo, error: OdooError
) -> None:
    odoo.answers = {"read": error}
    with pytest.raises(type(error)):
        await reads.get_record(odoo, COUNTRY, 57)
    # Only for Odoo's own refusal is it worth asking whether the id is readable.
    assert len(odoo.sent("read")) == (2 if type(error) is OdooRefused else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_from", [2, 3, 5])
async def test_a_login_refused_while_looking_for_fields_is_raised(
    odoo: FakeOdoo, fails_from: int
) -> None:
    def read(model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if len(odoo.sent("read")) >= fails_from:
            return OdooLoginRefused("Odoo refused the login.")
        if "phone_code" in args[1]:
            return OdooRefused("Odoo error: no")
        return odoo._read(model, args, kwargs)

    odoo.answers = {"read": read}
    with pytest.raises(OdooLoginRefused):
        await reads.get_record(odoo, COUNTRY, 57)


@pytest.mark.asyncio
@pytest.mark.parametrize("gone_after", range(1, 8))
@pytest.mark.parametrize("raises", [False, True])
async def test_a_record_that_vanishes_between_two_reads_is_missing(
    odoo: FakeOdoo, gone_after: int, raises: bool
) -> None:
    """Odoo leaves a deleted record out, or refuses when it computes a field."""

    def read(model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        if len(odoo.sent("read")) > gone_after:
            if raises and args[1] != ["id"]:
                return OdooRefused("Odoo error: Record does not exist or has been deleted.")
            return []
        if "phone_code" in args[1]:
            return OdooRefused("Odoo error: no")
        return odoo._read(model, args, kwargs)

    odoo.answers = {"read": read, "search": [57], "search_count": 1}
    with pytest.raises(OdooRefused, match=r"^Record not found: res\.country with ID 57$"):
        await reads.get_record(odoo, COUNTRY, 57)
    odoo.calls.clear()
    found = await reads.search_records(odoo, COUNTRY)
    assert found["records"] == []
    assert "1 record(s) of this page could not be read." in found["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [OdooRateLimited(5), OdooUnreachable(), OdooRefused("Odoo error: no")]
)
@pytest.mark.parametrize("while_checking", [False, True])
async def test_a_record_survives_a_failure_to_name_what_it_links_to(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch, error: OdooError, while_checking: bool
) -> None:
    check = odoo.check_access

    async def check_access(model: str, operation: str) -> None:
        if model == TAG and while_checking:
            raise error
        await check(model, operation)

    def read(model: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        return error if model == TAG else odoo._read(model, args, kwargs)

    monkeypatch.setattr(odoo, "check_access", check_access)
    odoo.answers = {"read": read}
    result = await reads.get_record(odoo, PARTNER, 900001, fields=["category_id", "child_ids"])
    assert result["record"]["category_id"] == [910001]
    assert list(result["related_summaries"]) == ["child_ids"]  # the others still have theirs
    refused_model = while_checking and isinstance(error, OdooRefused)
    if refused_model:  # closed, as usual
        assert result["metadata"] is None
    else:
        assert "names behind category_id could not be fetched" in result["metadata"]["note"]


@pytest.mark.asyncio
async def test_a_refused_login_is_not_an_empty_context_or_list(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(*_: Any) -> Any:
        raise OdooLoginRefused("Odoo refused the login.")

    monkeypatch.setattr(odoo, "check_access", refuse)
    monkeypatch.setattr(odoo, "operations", refuse)
    odoo.listed = [{"model": COUNTRY, "name": "Country"}]
    with pytest.raises(OdooLoginRefused):
        await reads.get_current_context(odoo)
    with pytest.raises(OdooLoginRefused):
        await reads.list_models(odoo)


@pytest.mark.asyncio
async def test_summaries_leave_out_long_lists_and_closed_models(odoo: FakeOdoo) -> None:
    odoo.off.add(TAG)
    odoo.records[PARTNER][900001]["child_ids"] = list(range(1, 22))
    result = await reads.get_record(odoo, PARTNER, 900001, fields=["category_id", "child_ids"])
    assert result["record"]["category_id"] == [910001]
    assert result["related_summaries"] is None
    assert len(odoo.sent("read")) == 1


# ---- the other tools ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_grouping_asks_for_one_group_more_than_it_shows(odoo: FakeOdoo) -> None:
    group = {"code": "X", "__extra_domain": [], "__count": 1}
    odoo.answers = _groups(*[group] * 101)
    result = await reads.aggregate_records(odoo, COUNTRY, groupby=["code"], limit=5000)
    assert odoo.sent("formatted_read_group")[0][2]["limit"] == 101
    assert len(result["groups"]) == 100
    assert result["has_more"] is True
    assert result["next_hint"] == "aggregate_records with offset=100, limit=100"
    odoo.answers = _groups(*[group] * 100)
    result = await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])
    assert (result["has_more"], result["next_hint"]) == (False, None)


@pytest.mark.asyncio
async def test_a_slow_model_list_comes_without_some_operations(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reads, "OPERATIONS_SECONDS", 0.05)
    odoo.listed = [{"model": m, "name": m} for m in (COUNTRY, "x.gone", "x.slow", PARTNER)]
    answer = odoo.operations

    async def operations(model: str) -> dict[str, bool]:
        if model == "x.slow":
            await asyncio.sleep(3600)
        return await answer(model)

    monkeypatch.setattr(odoo, "operations", operations)
    result = await reads.list_models(odoo)
    assert [m["operations"] for m in result["models"]] == [EDITABLE, None, None, EDITABLE]
    assert result["note"].startswith("What may be done with 2 of the models is not known yet")
    assert (result["total"], result["total_available"]) == (4, 4)


@pytest.mark.asyncio
async def test_the_model_list_reports_a_rate_limit(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def operations(model: str) -> dict[str, bool]:
        raise OdooRateLimited(5)

    monkeypatch.setattr(odoo, "operations", operations)
    odoo.listed = [{"model": COUNTRY, "name": "Country"}]
    with pytest.raises(OdooRateLimited):
        await reads.list_models(odoo)


@pytest.mark.asyncio
async def test_a_named_selection_field_is_shown_with_every_value(odoo: FakeOdoo) -> None:
    result = await reads.get_fields(odoo, PARTNER, field_names=["peppol_eas"])
    assert len(result["fields"][0]["selection"]) == 90
    assert (result["fields"][0]["selection_more"], result["note"]) == (None, None)
    result = await reads.get_fields(odoo, PARTNER, field_names=["__all__"])
    (entry,) = [e for e in result["fields"] if e["name"] == "peppol_eas"]
    assert (len(entry["selection"]), entry["selection_more"]) == (20, 70)
    assert result["note"].startswith("Selection lists over 20 values are cut")


@pytest.mark.asyncio
async def test_the_context_of_a_user_with_several_companies(odoo: FakeOdoo) -> None:
    odoo.records[USERS][7] = {**odoo.records[USERS][7], "company_ids": [1, 2], "tz": False}
    result = await reads.get_current_context(odoo)
    assert result["allowed_companies"] == [
        {"id": 1, "name": "Example Company"},
        {"id": 2, "name": "Second Company"},
    ]
    assert result["timezone"] is None
    assert "Second Company (id 2)" in result["text"]


@pytest.mark.asyncio
async def test_the_context_where_users_are_not_open(odoo: FakeOdoo) -> None:
    odoo.off.add(USERS)
    result = await reads.get_current_context(odoo)
    assert result.pop("text")
    assert set(result.values()) == {None}


# ---- grouping on Odoo 17 and 18 ----------------------------------------------

#: The connection layer tells these from every other refusal, by Odoo's words.
MISSING = {
    "17": "Odoo error: type object 'res.country' has no attribute 'formatted_read_group'",
    "18": "Odoo error: The method 'res.country.formatted_read_group' does not exist",
}
#: The module's own answer, for a method it does not know or does not allow.
MODULE_REFUSES = "Access denied by MCP for model 'res.country' method 'formatted_read_group'."
MONTH = {"from": "2026-01-01 00:00:00", "to": "2026-02-01 00:00:00"}

#: What `read_group` answers for a recorded case. It names an aggregate as we
#: ask it to, adds the count always, and repeats the whole domain.
OLD_GROUPS: dict[str, list[dict[str, Any]]] = {
    "by_month": [
        {
            "create_date:month": "January 2026",
            "__range": {"create_date:month": MONTH},
            "__count": 3,
            "__domain": ["&", ["name", "=like", "x"], ["create_date", ">=", MONTH["from"]]],
        }
    ],
    "count_only": [{"__count": 3, "__domain": []}],
    "empty_result": [],
    "empty_result_ungrouped": [{"__count": 0, "__domain": []}],
    "grouped": [
        {"currency_id": [125, "EUR"], "__count": 2, "__domain": []},
        {"currency_id": [4, "CHF"], "__count": 1, "__domain": []},
    ],
    "many2many": [
        {"category_id": [910001, f"{_NAME} tag"], "__count": 1, "__domain": []},
        {"category_id": False, "__count": 2, "__domain": []},
    ],
    "offset_past_the_end": [],
    "page_with_more": [
        {"code": "CH", "__count": 1, "__domain": []},
        {"code": "DE", "__count": 1, "__domain": []},
    ],
    "sum_with_order": [
        {"currency_id": [125, "EUR"], "__count": 2, "oc8_aggregate_0": 92, "__domain": []},
        {"currency_id": [4, "CHF"], "__count": 1, "oc8_aggregate_0": 41, "__domain": []},
    ],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("version", MISSING)
@pytest.mark.parametrize("name", OLD_GROUPS)
async def test_an_older_odoo_gives_the_recorded_groups(
    odoo: FakeOdoo, name: str, version: str
) -> None:
    case = _case(f"aggregate_records__{name}")
    given = case["arguments"]
    odoo.answers = {
        "formatted_read_group": OdooMethodMissing(MISSING[version]),
        "read_group": OLD_GROUPS[name],
    }
    assert await _run(odoo, case) == case["result"]
    expected = {
        "fields": ["oc8_aggregate_0:sum(phone_code)"] if name == "sum_with_order" else [],
        "groupby": given.get("groupby", []),
        "offset": given.get("offset", 0),
        "limit": given.get("limit", 100) + 1,
        "lazy": False,
    }
    if "order" in given:
        expected["orderby"] = {"phone_code:sum desc": "oc8_aggregate_0 desc"}.get(
            given["order"], given["order"]
        )
    assert odoo.sent("read_group") == [(given["model"], [given["domain"]], expected)]


@pytest.mark.asyncio
async def test_an_older_odoo_with_several_kinds_of_groups(odoo: FakeOdoo) -> None:
    """The expected domains are in the form Odoo 19 gives, seen live."""
    _with_properties(odoo)
    by = ["create_date:month", "write_date:month_number", "user_id", "name"]
    odoo.answers |= {
        "formatted_read_group": OdooMethodMissing(MISSING["18"]),
        "read_group": [
            {
                "create_date:month": "January 2026",
                "write_date:month_number": 3,
                "user_id": [5, "Jane"],
                "name": "x",
                "__range": {"create_date:month": MONTH},
                "__count": 1,
                "oc8_aggregate_0": 7,
                "oc8_aggregate_1": 2,
            },
            {
                "create_date:month": False,
                "write_date:month_number": False,
                "user_id": False,
                "name": False,
                "__range": {"create_date:month": False},
                "__count": 1,
                "oc8_aggregate_0": False,
                "oc8_aggregate_1": 1,
            },
        ],
    }
    result = await reads.aggregate_records(
        odoo,
        PARTNER,
        groupby=by,
        aggregates=["color:sum", "color:min"],
        order="color:min desc, name",
        context={"tz": "UTC"},
    )
    assert result["groups"] == [
        {
            "create_date:month": [MONTH["from"], "January 2026"],
            "write_date:month_number": 3,
            "user_id": [5, "Jane"],
            "name": "x",
            "__extra_domain": [
                *["&"] * 4,
                ["create_date", ">=", MONTH["from"]],
                ["create_date", "<", MONTH["to"]],
                ["write_date.month_number", "=", 3],
                ["user_id", "=", 5],
                ["name", "=", "x"],
            ],
            "color:sum": 7,
            "color:min": 2,
        },
        {
            **dict.fromkeys(by, False),
            "__extra_domain": [
                *["&"] * 3,
                ["create_date", "=", False],
                ["write_date", "=", False],
                ["user_id", "=", False],
                ["name", "=", False],
            ],
            "color:sum": False,
            "color:min": 1,
        },
    ]
    (_, _, sent) = odoo.sent("read_group")[0]
    assert sent["orderby"] == "oc8_aggregate_1 desc, name"
    assert sent["context"] == {"tz": "UTC"}


@pytest.mark.asyncio
async def test_that_the_method_is_missing_is_remembered_per_backend(odoo: FakeOdoo) -> None:
    old = {"formatted_read_group": OdooMethodMissing(MISSING["17"]), "read_group": []}
    odoo.answers = old
    for _ in range(3):
        await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])
    assert len(odoo.sent("formatted_read_group")) == 1
    assert len(odoo.sent("read_group")) == 3
    other = FakeOdoo()
    other.answers = _groups()
    await reads.aggregate_records(other, COUNTRY, groupby=["code"])
    assert len(other.sent("formatted_read_group")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OdooRefused("Odoo error: Invalid aggregate method 'median' for 'phone_code:median'."),
        OdooRefused(MISSING["18"]),
        OdooRefused("Odoo error: You are not allowed to access 'Country' (res.country) records."),
        OdooAccessDenied("Access denied by MCP for model 'res.country' method 'read_group'."),
        OdooAccessDenied(MODULE_REFUSES),
        OdooAccessDenied("Access denied: Model 'res.country' is not enabled for MCP access."),
        OdooLoginRefused(MODULE_REFUSES),
        OdooRateLimited(),
        OdooUnreachable(),
    ],
)
async def test_no_other_refusal_leads_to_the_old_method(odoo: FakeOdoo, error: OdooError) -> None:
    odoo.answers = {"formatted_read_group": error, "read_group": []}
    with pytest.raises(type(error)) as caught:
        await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])
    assert str(caught.value) == str(error)
    assert odoo.sent("read_group") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"groupby": ["parent_id.name"]},
        {"aggregates": ["color"]},
        {"aggregates": ["parent_id.color:sum"]},
    ],
)
async def test_what_the_old_method_cannot_do_is_refused(
    odoo: FakeOdoo, arguments: dict[str, Any]
) -> None:
    odoo.answers = {"formatted_read_group": OdooMethodMissing(MISSING["17"]), "read_group": []}
    with pytest.raises(OdooRefused, match=r"this Odoo version|needs a method"):
        await reads.aggregate_records(odoo, PARTNER, **arguments)
    assert odoo.sent("read_group") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["code,", ",code", "code, ,", ",", " , "])
@pytest.mark.parametrize("old", [False, True], ids=["new", "old"])
async def test_empty_terms_in_an_order_are_left_out(odoo: FakeOdoo, order: str, old: bool) -> None:
    missing = OdooMethodMissing(MISSING["17"])
    odoo.answers = {"formatted_read_group": missing if old else [], "read_group": []}
    await reads.aggregate_records(odoo, COUNTRY, groupby=["code"], order=order)
    ((_, _, sent),) = odoo.sent("read_group" if old else "formatted_read_group")
    given = sent.get("orderby" if old else "order")
    assert (given.strip() if given else given) == ("code" if "code" in order else None)


@pytest.mark.asyncio
async def test_the_old_method_answering_something_else_is_an_error(odoo: FakeOdoo) -> None:
    odoo.answers = {
        "formatted_read_group": OdooMethodMissing(MISSING["17"]),
        "read_group": [{"x": 1}],
    }
    with pytest.raises(OdooUnreachable, match="expected form"):
        await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])


@pytest.mark.asyncio
async def test_the_module_refusing_the_new_method_leads_to_the_old_one(odoo: FakeOdoo) -> None:
    odoo.answers = {
        "formatted_read_group": OdooMethodDenied(MODULE_REFUSES),
        "read_group": [{"code": "CH", "__count": 1}],
    }
    for _ in range(2):
        result = await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])
        assert result["groups"] == [
            {"code": "CH", "__extra_domain": [["code", "=", "CH"]], "__count": 1}
        ]
    assert len(odoo.sent("formatted_read_group")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing",
    [OdooMethodDenied(MODULE_REFUSES), OdooMethodMissing(MISSING["17"])],
    ids=["403", "17"],
)
@pytest.mark.parametrize(
    "error",
    [
        OdooAccessDenied("Access denied by MCP for model 'res.country' method 'read_group'."),
        OdooRefused("Odoo error: no"),
        OdooRateLimited(),
        OdooUnreachable(),
    ],
)
async def test_the_old_method_is_remembered_only_once_it_has_worked(
    odoo: FakeOdoo, missing: OdooError, error: OdooError
) -> None:
    odoo.answers = {"formatted_read_group": missing, "read_group": error}
    for _ in range(2):
        with pytest.raises(type(error)) as caught:
            await reads.aggregate_records(odoo, COUNTRY, groupby=["code"])
        assert str(caught.value) == str(error)
    assert len(odoo.sent("formatted_read_group")) == 2


# ---- names inside properties -------------------------------------------------


def _property(name: str, kind: str, value: Any, **more: Any) -> dict[str, Any]:
    return {"name": name, "type": kind, "string": name.title(), "value": value, **more}


#: As `read` returns the field: the definition of each property and its value.
#: Links come with their names, also in the default.
PROPERTIES = [
    _property("size", "integer", 3),
    _property("note", "char", "Jane"),
    _property("labels", "tags", ["a"], tags=[["a", "A", 1]]),
    _property("country", "many2one", [57, "Germany"], comodel=COUNTRY),
    _property("owner", "many2one", [5, "Jane"], comodel=USERS, default=[6, "Joe"]),
    _property("team", "many2many", [[5, "Jane"], [6, "Joe"]], comodel=USERS),
    _property("empty", "many2one", False, comodel=USERS),
    _property("gone", "many2one", [7, "Secret"], comodel="x.gone"),
    _property("nameless", "many2one", [8, "Secret"], comodel=False),
    _property("undefined", "many2many", [[9, "Secret"]]),
    _property("newkind", "many2any", [10, "Secret"]),
]
IDS_ONLY = {
    "owner": 5,
    "team": [5, 6],
    "gone": 7,
    "nameless": 8,
    "undefined": [9],
    "newkind": 10,
}
WITHHELD = "names of linked records in task_properties were withheld"


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [["task_properties"], ["__all__"]])
async def test_names_from_a_closed_model_are_withheld_from_properties(
    odoo: FakeOdoo, fields: list[str]
) -> None:
    odoo.off.add(USERS)
    odoo.records[PARTNER][900001]["task_properties"] = PROPERTIES
    odoo.answers = _found(900001)
    found = await reads.search_records(odoo, PARTNER, fields=fields)
    got = await reads.get_record(odoo, PARTNER, 900001, fields=fields)
    expected = [
        {**entry, "value": IDS_ONLY.get(entry["name"], entry["value"])} for entry in PROPERTIES
    ]
    expected[4]["default"] = 6
    for record in (found["records"][0], got["record"]):
        assert record["task_properties"] == expected
    for note in (found["note"], got["metadata"]["note"]):
        assert WITHHELD in note
    assert "Secret" not in json.dumps([found, got])


@pytest.mark.asyncio
async def test_names_in_properties_stay_when_the_model_is_open(odoo: FakeOdoo) -> None:
    entries = PROPERTIES[:7]
    odoo.records[PARTNER][900001]["task_properties"] = entries
    odoo.answers = _found(900001)
    found = await reads.search_records(odoo, PARTNER, fields=["task_properties"])
    got = await reads.get_record(odoo, PARTNER, 900001, fields=["task_properties"])
    assert found["records"][0]["task_properties"] == entries
    assert got["record"]["task_properties"] == entries
    assert (found["note"], got["metadata"]) == (None, None)


@pytest.mark.asyncio
async def test_a_failed_check_withholds_the_names_and_keeps_the_record(
    odoo: FakeOdoo, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = odoo.check_access

    async def check_access(model: str, operation: str) -> None:
        if model == USERS:
            raise OdooRateLimited(5)
        await check(model, operation)

    monkeypatch.setattr(odoo, "check_access", check_access)
    odoo.records[PARTNER][900001]["task_properties"] = PROPERTIES[4:5]
    got = await reads.get_record(odoo, PARTNER, 900001, fields=["task_properties"])
    assert got["record"]["task_properties"][0]["value"] == 5
    assert WITHHELD in got["metadata"]["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape", [{"owner": [5, "Jane"]}, [[5, "Jane"]], "Jane", [{"value": [5, "Jane"]}]]
)
async def test_properties_in_an_unknown_shape_show_no_names(odoo: FakeOdoo, shape: Any) -> None:
    odoo.records[PARTNER][900001]["task_properties"] = shape
    got = await reads.get_record(odoo, PARTNER, 900001, fields=["task_properties"])
    assert "Jane" not in json.dumps(got)
    assert WITHHELD in got["metadata"]["note"]


@pytest.mark.asyncio
async def test_defaults_in_a_property_definition_show_no_names(odoo: FakeOdoo) -> None:
    _with_properties(odoo)
    odoo.off.add(USERS)
    entry = {"name": "owner", "type": "many2one", "comodel": USERS, "default": [6, "Joe"]}
    odoo.records[COUNTRY][57]["task_definition"] = [entry]
    got = await reads.get_record(odoo, COUNTRY, 57, fields=["task_definition"])
    assert got["record"]["task_definition"] == [{**entry, "default": 6}]


@pytest.mark.asyncio
async def test_records_without_properties_cost_no_extra_check(odoo: FakeOdoo) -> None:
    # An empty link shows no name either.
    odoo.records[PARTNER][900001]["task_properties"] = PROPERTIES[6:7]
    odoo.answers = _found(900001) | _groups()
    await reads.search_records(odoo, PARTNER, fields=["name"])
    await reads.get_record(odoo, PARTNER, 900001, fields=["name", "task_properties"])
    await reads.aggregate_records(odoo, PARTNER, groupby=["user_id", "create_date:month"])
    assert odoo.checked == {PARTNER}
    assert [c[1] for c in odoo.calls].count("fields_get") == 1


def test_a_record_shows_no_property_names_unless_told_that_the_model_is_open() -> None:
    """The write tools share this function."""
    row = {"id": 1, "task_properties": PROPERTIES[4:5]}
    args = (PARTNER, row, ["task_properties"], PARTNER_FIELDS)
    assert "Jane" not in json.dumps(fields_module.record_values(*args))
    shown = fields_module.record_values(*args, open_models={USERS})
    assert shown["task_properties"] == PROPERTIES[4:5]


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [False, True])
@pytest.mark.parametrize("comodel", [USERS, "x.gone", False, None])
async def test_a_grouping_by_a_property_of_a_closed_model_shows_ids_only(
    odoo: FakeOdoo, comodel: Any, old: bool
) -> None:
    _with_properties(odoo)
    odoo.off.add(USERS)
    definition = odoo.records[COUNTRY][57]["task_definition"][0]
    if comodel is None:
        del definition["comodel"]
    else:
        definition["comodel"] = comodel
    spec = "task_properties.owner"
    group = {spec: [5, "Jane"], "__extra_domain": [[spec, "=", 5]], "__count": 1}
    nobody = {spec: False, "__extra_domain": [[spec, "=", False]], "__count": 2}
    if old:
        odoo.answers |= {
            "formatted_read_group": OdooMethodMissing(MISSING["18"]),
            "read_group": [{spec: [5, "Jane"], "__count": 1}, {spec: False, "__count": 2}],
        }
    else:
        odoo.answers |= _groups(group, nobody)
    result = await reads.aggregate_records(odoo, PARTNER, groupby=[spec])
    assert result["groups"] == [{**group, spec: 5}, nobody]
    assert "names of linked records in task_properties.owner were withheld" in result["note"]


@pytest.mark.asyncio
async def test_a_grouping_by_a_property_of_an_open_model_keeps_the_names(odoo: FakeOdoo) -> None:
    _with_properties(odoo)
    group = {"task_properties.owner": [5, "Jane"], "__extra_domain": [], "__count": 1}
    odoo.answers |= _groups(group)
    result = await reads.aggregate_records(odoo, PARTNER, groupby=["task_properties.owner"])
    assert result["groups"] == [group]
    assert "note" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("comodel", [False, "x.gone"])
async def test_a_filter_on_a_property_without_a_known_model_is_refused(
    odoo: FakeOdoo, comodel: Any
) -> None:
    _with_properties(odoo)
    odoo.records[COUNTRY][57]["task_definition"][0]["comodel"] = comodel
    with pytest.raises(OdooRefused):
        await reads.search_records(odoo, PARTNER, domain=[["task_properties.owner", "ilike", "J"]])
    assert not odoo.sent("search_count")
