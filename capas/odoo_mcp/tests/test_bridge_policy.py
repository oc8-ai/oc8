"""What the areas chosen on an Odoo login allow on the direct way.

The first part is the evaluation of the list itself. The second runs every
tool and resource against `odoo_direct_server`, with models that hold data of
closed ones: nobody on Odoo's side checks the list, so nothing may get past.
"""

from __future__ import annotations

import base64
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from mcp.shared.exceptions import MCPError

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
TESTS = str(Path(__file__).resolve().parent)


def _evict() -> None:
    """`mcp_bridge` is a package name several capas share, and sys.modules is
    keyed by name: drop any cached copy before and after the import below."""
    for _stale in [n for n in sys.modules if n == "mcp_bridge" or n.startswith("mcp_bridge.")]:
        del sys.modules[_stale]


_evict()
sys.path[:0] = [str(PLUGIN_ROOT), TESTS]

from mcp_bridge import config, direct_backend, outbound, server  # noqa: E402
from mcp_bridge.backend import OPERATIONS  # noqa: E402
from mcp_bridge.errors import OdooAccessDenied  # noqa: E402
from mcp_bridge.policy import AREAS, Policy  # noqa: E402
from mcp_bridge.tools import TOOLS  # noqa: E402
from odoo_direct_server import DB, KEY, LOGIN, UID, Call, DirectOdoo, Raised  # noqa: E402
from odoo_module_server import Reply, matches  # noqa: E402

sys.path.remove(TESTS)
sys.path.remove(str(PLUGIN_ROOT))
_evict()

WHERE = "the areas of the Odoo login in oc8"
BASICS = [
    "ir.model",
    "res.company",
    "res.country",
    "res.country.state",
    "res.currency",
    "res.lang",
    "res.users",
]
LEVELS = ("read", "write", "delete")


def _policy(**entries: Any) -> Policy:
    """`res_partner="read"` is an entry for `res.partner`, `area_crm` one for
    the area."""
    names = {k if k.startswith("area_") else k.replace("_", "."): v for k, v in entries.items()}
    return Policy.parse(json.dumps(names))


# ---- the list ----------------------------------------------------------------

#: What each area opens: up to the chosen level, and only for reading.
AGREED = {
    "area_contacts": ("res.partner res.partner.category", "res.partner.industry"),
    "area_crm": ("crm.lead crm.tag", "crm.stage crm.team crm.lost.reason"),
    "area_sales": (
        "sale.order sale.order.line",
        "crm.team crm.tag product.product product.template account.tax product.pricelist",
    ),
    "area_helpdesk": ("helpdesk.ticket helpdesk.tag", "helpdesk.stage helpdesk.team"),
    "area_project": (
        "project.project project.task project.tags",
        "project.task.type project.milestone",
    ),
    "area_products": ("product.template product.product product.category", "uom.uom account.tax"),
    "area_calendar": ("calendar.event", "calendar.event.type calendar.alarm calendar.attendee"),
    "area_activities": ("mail.activity", "mail.activity.type"),
    "area_files": ("ir.attachment", "mail.message"),
}


def test_the_areas_are_the_agreed_ones() -> None:
    assert {area: dict(models) for area, models in AREAS.items()} == {
        area: dict.fromkeys(chosen.split(), "delete") | dict.fromkeys(only_read.split(), "read")
        for area, (chosen, only_read) in AGREED.items()
    }


@pytest.mark.parametrize("area", AGREED)
@pytest.mark.parametrize("level", LEVELS)
def test_an_area_opens_its_models_and_the_basics(area: str, level: str) -> None:
    policy = _policy(**{area: level})
    chosen, only_read = (models.split() for models in AGREED[area])
    assert {m: policy.level(m) for m in chosen} == dict.fromkeys(chosen, level)
    others = only_read + BASICS
    assert {m: policy.level(m) for m in others} == dict.fromkeys(others, "read")
    assert sorted(policy.models()) == sorted({*chosen, *others})


DAMAGED = [
    "{",
    "null",
    "[]",
    '"res.partner"',
    "1",
    "res.partner=write",
    '[["res.partner", "write"]]',
    '{"res.partner":"read","res.partner":"write"}',
    '{"area_crm":"read","area_crm":"read"}',
    '{"area_crm":"read"} x',
    "[" * 200_000,
    '{"a":' * 200_000,
    '{"res.partner":' + "9" * 5000 + "}",
]


@pytest.mark.parametrize("number", range(3 + len(DAMAGED)))
def test_an_empty_or_damaged_list_opens_nothing(number: int) -> None:
    raw = ["", " \n", "{}", *DAMAGED][number]
    policy = Policy.parse(raw)
    assert policy.models() == []
    for model in ("res.partner", "crm.lead", *BASICS):
        assert policy.level(model) is None
        reason = policy.reason(model)
        assert model in reason
        assert WHERE in reason
        assert ("could not be read" in reason) is (raw in DAMAGED)


@pytest.mark.parametrize("level", ["Write", "read ", "", "all", "unlink", None, True, 1, [], {}])
def test_an_unknown_level_closes_its_entry_only(level: Any) -> None:
    policy = _policy(area_crm="write", area_files=level, crm_lead=level, sale_order="read")
    assert policy.level("crm.lead") is None  # although the area opens it
    assert policy.level("ir.attachment") is None
    assert (policy.level("crm.tag"), policy.level("sale.order")) == ("write", "read")
    assert "crm.lead" not in policy.models()
    for model in ("crm.lead", "ir.attachment"):
        assert "could not be read" in policy.reason(model)
        assert WHERE in policy.reason(model)


def test_nothing_else_opens_when_no_entry_grants_anything() -> None:
    for entries in (
        {"area_nowhere": "delete"},
        {"area_crm": "full"},
        {"res.partner": 1},
        {"ir.cron": "read"},
        {"Res.Partner": "read"},
        {"": "read"},
    ):
        policy = Policy.parse(json.dumps(entries))
        assert policy.models() == [], entries
        assert policy.level("res.users") is None


def test_a_basic_model_with_an_unknown_level_stays_closed() -> None:
    policy = _policy(area_crm="read", res_users="full")
    assert policy.level("res.users") is None
    assert policy.level("res.company") == "read"


def test_an_unknown_area_grants_nothing_and_is_told() -> None:
    policy = _policy(area_accounting="write", res_partner="read")
    assert policy.level("area_accounting") is None
    assert policy.level("account.move") is None
    assert "could not be read" in policy.reason("account.move")
    assert "could not be read" not in _policy(res_partner="read").reason("account.move")


def test_a_single_model_opens_the_basics_as_well() -> None:
    policy = _policy(res_bank="read")
    assert sorted(policy.models()) == sorted(["res.bank", *BASICS])


def test_of_two_areas_the_higher_level_counts() -> None:
    for entries in (
        {"area_sales": "delete", "area_products": "write"},
        {"area_products": "write", "area_sales": "delete"},
    ):
        policy = _policy(**entries)
        assert policy.level("product.product") == "write"
        assert policy.level("account.tax") == "read"
        assert policy.level("sale.order") == "delete"


@pytest.mark.parametrize(
    ("entries", "model", "level"),
    [
        ({"area_crm": "delete", "crm_lead": "read"}, "crm.lead", "read"),
        ({"crm_lead": "read", "area_crm": "delete"}, "crm.lead", "read"),
        ({"area_crm": "read", "crm_lead": "delete"}, "crm.lead", "delete"),
        ({"area_crm": "read", "crm_stage": "write"}, "crm.stage", "write"),
        ({"res_country": "write"}, "res.country", "write"),
    ],
)
def test_a_model_by_name_wins_over_its_areas(
    entries: dict[str, str], model: str, level: str
) -> None:
    assert _policy(**entries).level(model) == level


@pytest.mark.parametrize("level", ["write", "delete"])
@pytest.mark.parametrize(
    "model", ["res.users", "res.company", "ir.model", "mail.template", "website.page"]
)
def test_some_models_are_never_more_than_readable(model: str, level: str) -> None:
    policy = Policy.parse(json.dumps({model: level}))
    assert policy.level(model) == "read"
    for part in (model, "only be read", WHERE):
        assert part in policy.reason(model)


NEVER = [
    "ir.cron",
    "ir.actions.server",
    "ir.model.fields",
    "ir.model.access",
    "ir.config_parameter",
    "ir.attachment.extra",
    "base.language.install",
    "base_import.import",
    "auth.oauth.provider",
    "auth_totp.device",
    "auth",
    "res.users.apikeys",
    "res.users.log",
    "res.groups",
    "res.groups.privilege",
    "res.config",
    "res.config.settings",
    "ai.agent.source",
    "ai.embedding",
    "iap.account",
    "payment.provider",
    "fetchmail.server",
    "mcp.server.config",
    "bus.bus",
]


@pytest.mark.parametrize("model", NEVER)
def test_some_models_are_never_open(model: str) -> None:
    policy = Policy.parse(json.dumps({model: "delete", "area_crm": "write"}))
    assert policy.level(model) is None
    assert model not in policy.models()
    assert policy.level("crm.lead") == "write"
    for part in (model, "never open", WHERE):
        assert part in policy.reason(model)


@pytest.mark.parametrize(
    "model", ["account.payment", "crm.ai.thing", "business.x", "iaps.x", "resource.resource"]
)
def test_only_these_are_never_open(model: str) -> None:
    assert Policy.parse(json.dumps({model: "write"})).level(model) == "write"


@pytest.mark.parametrize(
    "model",
    [
        "IR.cron",
        "Ir.Cron",
        " ir.cron",
        "ir.cron ",
        "ir.cron\n",
        "ir..cron",
        ".ir.cron",
        "ir.cron.",
        "ir/cron",
        "\u0131r.cron",
        "ir\u2024cron",
        "res.partner\n",
        "Res.Partner",
        "res.partner/../ir.cron",
        "",
    ],
)
def test_a_name_that_is_not_plain_is_closed(model: str) -> None:
    policy = Policy.parse(json.dumps({model: "delete", "res.partner": "write"}))
    assert policy.level(model) is None
    assert model not in policy.models()
    assert WHERE in policy.reason(model)


def test_the_list_is_not_shown() -> None:
    assert "crm" not in repr(_policy(area_crm="read"))


# ---- every tool and resource -------------------------------------------------

LEAD, PARTNER, STAGE, ORDER = "crm.lead", "res.partner", "crm.stage", "sale.order"
ATTACHMENT, MESSAGE, ACTIVITY = "ir.attachment", "mail.message", "mail.activity"
VARIANT, TEMPLATE, MODELS = "product.product", "product.template", "ir.model"
LOG = "x.log"
SECRET = "TOPSECRET"
#: Leads and what belongs to them are open, partners and orders are not.
CHOSEN = {
    "area_crm": "delete",
    "area_files": "delete",
    "area_activities": "delete",
    VARIANT: "delete",
    LOG: "read",
}


def _env(url: str, models: str) -> dict[str, str]:
    return {
        "ODOO_URL": url,
        "ODOO_DB": DB,
        "ODOO_USER": LOGIN,
        "ODOO_PASSWORD": KEY,
        "ODOO_API_KEY": KEY,
        "ODOO_ACCESS": "direct",
        "ODOO_MODELS": models,
        outbound.ALLOWED_ENV: "127.0.0.1",
    }


def f(kind: str, relation: str | None = None, **more: Any) -> dict[str, Any]:
    entry = {"type": kind, "string": kind, "required": False, "readonly": False, "store": True}
    return entry | ({"relation": relation} if relation else {}) | more


def taken(kind: str, path: str, relation: str | None = None, **more: Any) -> dict[str, Any]:
    """A related field: Odoo gives it with the record it stands in."""
    return f(kind, relation, related=path, **({"store": False} | more))


COMMON = {
    "id": f("integer", readonly=True),
    "display_name": f("char", readonly=True, store=False),
    "name": f("char"),
}
OWNER = {"res_model": f("char"), "res_id": f("many2one_reference")}
#: Fields of a lead that show data of a closed model, or may do so.
CLOSED_FIELDS = {
    "partner_vat": taken("char", "partner_id.vat"),
    "partner_stored": taken("char", "partner_id.vat", store=True),
    "partner_again": taken("char", "partner_vat"),
    "partner_image": taken("binary", "partner_id.image"),
    "partner_parent_id": taken("many2one", "partner_id.parent_id", PARTNER),
    "stage_vat": taken("char", "stage_id.owner_vat"),
    "parent_stage_id": taken("many2one", "partner_id.stage_id", STAGE),
    "parent_stage_code": taken("char", "parent_stage_id.code"),
    "lost_link": taken("char", "gone_id.code"),
    "lost_field": taken("char", "stage_id.gone"),
    "file_text": taken("text", "file_id.index_content"),
    "log_text": taken("text", "log_id.name"),
    # Not what Odoo shows for a link to them: another name, and several.
    "order_called": taken("char", "order_id.name"),
    "order_labels": taken("char", "order_ids.display_name"),
}
FIELDS: dict[str, dict[str, Any]] = {
    LEAD: {
        **COMMON,
        "partner_id": f("many2one", PARTNER),
        "stage_id": f("many2one", STAGE),
        "user_id": f("many2one", "res.users"),
        "order_ids": f("one2many", ORDER, relation_field="opportunity_id"),
        "message_ids": f("one2many", MESSAGE, relation_field="res_id"),
        "file_id": f("many2one", ATTACHMENT),
        "order_id": f("many2one", ORDER),
        "log_id": f("many2one", LOG),
        "stage_code": taken("char", "stage_id.code"),
        "stage_name": taken("char", "stage_id.name"),
        "partner_label": taken("char", "partner_id.display_name"),
        "partner_called": taken("char", "partner_id.name"),
        **CLOSED_FIELDS,
    },
    STAGE: {
        **COMMON,
        "code": f("char"),
        "owner_id": f("many2one", PARTNER),
        "owner_vat": taken("char", "owner_id.vat"),
    },
    PARTNER: {
        **COMMON,
        "vat": f("char"),
        "image": f("binary"),
        "parent_id": f("many2one", PARTNER),
        "stage_id": f("many2one", STAGE),
    },
    ORDER: dict(COMMON),
    "res.users": {
        **COMMON,
        "login": f("char"),
        "tz": f("char"),
        "company_id": f("many2one", "res.company"),
        "company_ids": f("many2many", "res.company"),
        "partner_id": f("many2one", PARTNER),
        "name": taken("char", "partner_id.name"),
        "email": taken("char", "partner_id.email"),
    },
    "res.company": dict(COMMON),
    VARIANT: {
        **COMMON,
        "product_tmpl_id": f("many2one", TEMPLATE),
        "name": taken("char", "product_tmpl_id.name"),
        "list_price": taken("float", "product_tmpl_id.list_price"),
    },
    TEMPLATE: {**COMMON, "list_price": f("float")},
    ATTACHMENT: {
        **COMMON,
        **OWNER,
        "res_field": f("char"),
        "datas": f("binary"),
        "index_content": f("text"),
        "mimetype": f("char"),
        "type": f("char"),
        "url": f("char"),
        "file_size": f("integer"),
        "create_date": f("datetime"),
    },
    MESSAGE: {
        **COMMON,
        "model": f("char"),
        "res_id": f("many2one_reference"),
        "body": f("html"),
        "author_id": f("many2one", PARTNER),
        "author_vat": taken("char", "author_id.vat"),
    },
    ACTIVITY: {
        **COMMON,
        **OWNER,
        "res_model_id": f("many2one", MODELS),
        "res_model": taken("char", "res_model_id.model", store=True),
        "summary": f("char"),
    },
    MODELS: {**COMMON, "model": f("char")},
    # Not a known one: whose its rows are comes from further away.
    LOG: {
        **COMMON,
        "between_id": f("many2one", ORDER),
        "res_model": taken("char", "between_id.file_id.res_model"),
    },
}
OPEN_ROW, CLOSED_ROW, FREE_ROW = 1, 2, 3
MODEL_IDS = {name: i for i, name in enumerate(FIELDS, 40)}


def _owned(owner_field: str, text: str, **content: Any) -> dict[int, dict[str, Any]]:
    """A row of a lead, one of a partner and one of nobody."""
    rows = {}
    for i, owner in ((OPEN_ROW, LEAD), (CLOSED_ROW, PARTNER), (FREE_ROW, False)):
        said = SECRET if i == CLOSED_ROW else f"row {i}"
        rows[i] = {"id": i, "name": said, "display_name": said, text: said, owner_field: owner}
        rows[i] |= {"res_id": 1 if owner else False, **content}
    return rows


class Tables:
    """The data behind a `DirectOdoo`. It checks nothing by itself."""

    def __init__(self) -> None:
        self.fields = {model: dict(fields) for model, fields in FIELDS.items()}
        lead: dict[str, Any] = {
            "id": 1,
            "display_name": "Lead",
            "name": "Lead",
            "partner_id": [4, "Jane"],
            "partner_label": "Jane",
            "stage_id": [5, "New"],
            "order_ids": [6],
            "message_ids": [1],
            **dict.fromkeys(CLOSED_FIELDS, SECRET),
        }
        me = {"name": "Me", "login": "me", "tz": "UTC", "email": SECRET}
        me |= {"company_id": [1, "Mine"], "company_ids": [1]}
        file = {"res_field": False, "mimetype": "text/plain", "type": "binary", "url": False}
        file |= {"file_size": 5, "create_date": "2026-01-15 12:00:00", "datas": FILE}
        self.rows: dict[str, dict[int, dict[str, Any]]] = {
            LEAD: {1: lead},
            STAGE: {5: {"id": 5, "name": "New", "owner_vat": SECRET}},
            PARTNER: {4: {"id": 4, "name": "Jane", "vat": SECRET}},
            ORDER: {6: {"id": 6, "display_name": SECRET, "name": SECRET}},
            "res.users": {UID: {"id": UID, "display_name": "Me", **me}},
            "res.company": {1: {"id": 1, "name": "Mine"}},
            VARIANT: {8: {"id": 8, "name": "Desk", "list_price": SECRET}},
            TEMPLATE: {9: {"id": 9, "name": SECRET}},
            ATTACHMENT: _owned("res_model", "index_content", **file),
            MESSAGE: _owned("model", "body", author_id=[4, "Jane"], author_vat=SECRET),
            ACTIVITY: _owned("res_model", "summary", res_model_id=False),
            MODELS: {
                i: {"id": i, "model": m, "name": f"Name of {m}"} for m, i in MODEL_IDS.items()
            },
        }

    def run(self, call: Call) -> Any:
        return getattr(self, f"_{call.method}")(call.model, *call.args, **call.kwargs)

    def _found(self, model: str, domain: list[Any]) -> list[int]:
        rows = self.rows[model].items()
        return [i for i, row in rows if matches(domain, lambda n, r=row: r.get(n, False))]

    def _fields_get(self, model: str, attributes: list[str], allfields: Any = None) -> Any:
        return {
            name: {k: v for k, v in entry.items() if k in attributes}
            for name, entry in self.fields[model].items()
            if not allfields or name in allfields
        }

    def _search(self, model: str, domain: list[Any], **more: Any) -> Any:
        return self._found(model, domain)[: more.get("limit")]

    def _search_count(self, model: str, domain: list[Any], context: Any = None) -> int:
        return len(self._found(model, domain))

    def _formatted_read_group(
        self, model: str, domain: list[Any], groupby: list[str], limit: int, **more: Any
    ) -> Any:
        found = [self.rows[model][i] for i in self._found(model, domain)]
        keys = [tuple(row.get(name, False) for name in groupby) for row in found]
        return [
            {**dict(zip(groupby, key, strict=True)), "__count": keys.count(key)}
            for key in dict.fromkeys(keys)
        ][:limit]

    def _read(self, model: str, ids: list[int], fields: list[str], context: Any = None) -> Any:
        rows = self.rows[model]
        return [{"id": i, **{n: rows[i].get(n, False) for n in fields}} for i in ids if i in rows]

    def _create(self, model: str, values: Any, context: Any = None) -> Any:
        return [90 + i for i in range(len(values))] if isinstance(values, list) else 90

    def _write(self, model: str, ids: list[int], values: Any, context: Any = None) -> bool:
        return True

    def _unlink(self, model: str, ids: list[int]) -> bool:
        return True

    def _message_post(self, model: str, ids: list[int], **message: Any) -> int:
        return 77


FILE = base64.b64encode(b"hello").decode()


class Odoo(DirectOdoo):
    def __init__(self) -> None:
        super().__init__(19)
        self.tables = Tables()
        self.run = self.tables.run

    @property
    def changes(self) -> list[Call]:
        changing = ("create", "write", "unlink", "message_post")
        return [call for call in self.calls if call.method in changing]


@pytest_asyncio.fixture
async def odoo() -> AsyncIterator[Odoo]:
    fake = Odoo()
    await fake.start()
    yield fake
    await fake.stop()


@asynccontextmanager
async def _bridge(odoo: Odoo, **changes: str | None) -> AsyncIterator[Any]:
    chosen = {k: v for k, v in (CHOSEN | changes).items() if v is not None}
    made = server.Bridge(_env(odoo.url, json.dumps(chosen)))
    try:
        yield made
    finally:
        await made.aclose()


@pytest_asyncio.fixture
async def bridge(odoo: Odoo) -> AsyncIterator[Any]:
    async with _bridge(odoo) as made:
        yield made


async def _result(bridge: Any, name: str, /, **arguments: Any) -> dict[str, Any]:
    answer = await bridge.call_tool(name, arguments)
    assert answer.is_error is False, answer.content[0].text
    assert SECRET not in answer.model_dump_json()
    return answer.structured_content


async def _refusal(bridge: Any, name: str, /, **arguments: Any) -> str:
    answer = await bridge.call_tool(name, arguments)
    assert answer.is_error is True, answer.structured_content
    assert SECRET not in answer.content[0].text
    return answer.content[0].text


async def _text(bridge: Any, uri: str) -> str:
    text = (await bridge.read_resource(uri)).text
    assert SECRET not in text
    return text


async def _unreadable(bridge: Any, uri: str) -> str:
    with pytest.raises(MCPError) as caught:
        await bridge.read_resource(uri)
    assert SECRET not in caught.value.error.message
    return caught.value.error.message


@pytest.mark.parametrize("level", [None, *LEVELS])
@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.asyncio
async def test_each_level_allows_its_operations(level: str | None, operation: Any) -> None:
    """Answered from the list; there is no Odoo at this address."""
    settings = config.from_env(
        _env("http://127.0.0.1:9", json.dumps({PARTNER: level} if level else {}))
    )
    backend = direct_backend.DirectBackend(settings, Policy.parse(settings.models))
    allowed = {
        None: [],
        "read": ["read"],
        "write": ["read", "write", "create"],
        "delete": ["read", "write", "create", "unlink"],
    }[level]
    assert (await backend.operations(PARTNER))[operation] is (operation in allowed)
    if operation in allowed:
        await backend.check_access(PARTNER, operation)
    else:
        with pytest.raises(OdooAccessDenied, match=r"'res\.partner'.*" + WHERE):
            await backend.check_access(PARTNER, operation)
    await backend.aclose()


#: What each tool is given besides the model. None: it takes no model.
ON_A_MODEL: dict[str, dict[str, Any] | None] = {
    "search_records": {},
    "get_record": {"record_id": 4},
    "get_fields": {},
    "get_current_context": None,
    "list_models": None,
    "list_resource_templates": None,
    "aggregate_records": {},
    "create_record": {"values": {"name": "x"}},
    "create_records": {"records": [{"name": "x"}]},
    "update_record": {"record_id": 4, "values": {"name": "x"}},
    "update_records": {"record_ids": [4], "values": {"name": "x"}},
    "delete_record": {"record_id": 4},
    "post_message": {"record_id": 4, "body": "x"},
    "read_attachment": None,
    "list_record_attachments": {"record_id": 4},
    "upload_attachment": {"record_id": 4, "name": "a.txt", "data": FILE},
}


def test_every_tool_is_here() -> None:
    assert set(ON_A_MODEL) == {tool.name for tool in TOOLS}


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [PARTNER, "ir.cron", "res.groups", "x.none"])
@pytest.mark.parametrize("tool", [name for name, given in ON_A_MODEL.items() if given is not None])
async def test_no_tool_reaches_a_closed_model(
    odoo: Odoo, bridge: Any, tool: str, model: str
) -> None:
    text = await _refusal(bridge, tool, model=model, **(ON_A_MODEL[tool] or {}))
    assert f"'{model}'" in text
    assert WHERE in text
    assert odoo.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["record/4", "search", "count", "fields", "record/4/image"])
async def test_no_resource_reaches_a_closed_model(odoo: Odoo, bridge: Any, path: str) -> None:
    text = await _unreadable(bridge, f"odoo://{PARTNER}/{path}")
    assert f"'{PARTNER}'" in text
    assert WHERE in text
    assert odoo.requests == []


@pytest.mark.asyncio
async def test_files_need_their_area(odoo: Odoo) -> None:
    lead = {"model": LEAD, "record_id": 1}
    async with _bridge(odoo, area_files=None) as bridge:
        for text in (
            await _refusal(bridge, "read_attachment", attachment_id=1),
            await _refusal(bridge, "read_attachment", uri="odoo://attachment/1"),
            await _unreadable(bridge, "odoo://attachment/1"),
            await _refusal(bridge, "list_record_attachments", **lead),
            await _refusal(bridge, "upload_attachment", **lead, name="a", data=FILE),
        ):
            assert f"'{ATTACHMENT}'" in text
            assert WHERE in text
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_the_open_ones_work(bridge: Any) -> None:
    """So that the refusals here have the reason they seem to have."""
    lead = {"model": LEAD, "record_id": 1}
    by_stage = [["stage_id.name", "=", "New"]]
    await _result(bridge, "search_records", model=LEAD, domain=by_stage, order="stage_id.code")
    record = (await _result(bridge, "get_record", **lead))["record"]
    assert record["partner_id"] == [4, "Jane"]  # Odoo returns this name anyway
    assert (await _result(bridge, "create_record", model=LEAD, values={"name": "x"}))["success"]
    assert (await _result(bridge, "post_message", **lead, body="x"))["message_id"] == 77
    assert (await _result(bridge, "delete_record", **lead))["deleted_id"] == 1
    assert (await _result(bridge, "upload_attachment", **lead, name="a", data=FILE))["success"]
    assert (await _result(bridge, "list_record_attachments", **lead))["total"] == 1
    assert (await _result(bridge, "read_attachment", attachment_id=1))["text"] == "hello"
    assert "Lead" in await _text(bridge, f"odoo://{LEAD}/record/1")


@pytest.mark.asyncio
async def test_a_lower_level_changes_nothing(odoo: Odoo) -> None:
    async with _bridge(odoo, area_crm="read") as bridge:
        for tool in (
            "create_record",
            "create_records",
            "update_record",
            "update_records",
            "delete_record",
            "post_message",
            "upload_attachment",
        ):
            text = await _refusal(bridge, tool, model=LEAD, **(ON_A_MODEL[tool] or {}))
            assert f"'{LEAD}'" in text
            assert WHERE in text
    async with _bridge(odoo, area_crm="write") as bridge:
        text = await _refusal(bridge, "delete_record", model=LEAD, record_id=1)
        assert "'unlink' not allowed" in text
        me = {"model": "res.users", "record_id": UID}
        text = await _refusal(bridge, "update_record", **me, values={"tz": "x"})
        assert "only be read" in text
    assert odoo.changes == []


# ---- queries -----------------------------------------------------------------

THROUGH_PARTNER: list[tuple[str, dict[str, Any]]] = [
    ("search_records", {"domain": [["partner_id.vat", "=", "x"]]}),
    ("search_records", {"domain": '[["partner_id.vat", "=", "x"]]'}),
    ("search_records", {"domain": [["partner_id", "ilike", "x"]]}),
    ("search_records", {"domain": [["partner_id", "child_of", 4]]}),
    ("search_records", {"domain": [["partner_id", "any", [["vat", "=", "x"]]]]}),
    ("search_records", {"domain": [["partner_id", "NOT ANY", [["vat", "=", "x"]]]]}),
    ("search_records", {"domain": ["|", ["name", "=", "x"], ["stage_id.owner_id.vat", "=", "x"]]}),
    ("search_records", {"order": "partner_id.vat desc"}),
    ("aggregate_records", {"domain": [["partner_id.vat", "=", "x"]]}),
    ("aggregate_records", {"groupby": ["partner_id.vat"]}),
    ("aggregate_records", {"aggregates": ["partner_id.vat:max"]}),
    ("aggregate_records", {"groupby": ["name"], "order": "partner_id.vat"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "query"), THROUGH_PARTNER)
async def test_no_query_goes_through_a_closed_model(
    odoo: Odoo, bridge: Any, tool: str, query: dict[str, Any]
) -> None:
    text = await _refusal(bridge, tool, model=LEAD, **query)
    assert f"'{PARTNER}'" in text
    assert WHERE in text
    assert {call.method for call in odoo.calls} == {"fields_get"}
    assert PARTNER not in {call.model for call in odoo.calls}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CLOSED_FIELDS)
async def test_a_field_with_data_of_a_closed_model_is_closed(
    odoo: Odoo, bridge: Any, name: str
) -> None:
    for tool, query in (
        ("get_record", {"record_id": 1, "fields": [name]}),
        ("search_records", {"fields": ["name", name]}),
        ("search_records", {"domain": [[name, "!=", False]]}),
        ("search_records", {"order": f"{name} desc"}),
        ("aggregate_records", {"groupby": [name]}),
        ("aggregate_records", {"aggregates": [f"{name}:max"]}),
    ):
        text = await _refusal(bridge, tool, model=LEAD, **query)
        assert f"'{name}'" in text
        assert WHERE in text
    assert {call.method for call in odoo.calls} == {"fields_get"}


@pytest.mark.asyncio
async def test_nor_is_it_reached_from_another_model(odoo: Odoo, bridge: Any) -> None:
    query = [["stage_id.owner_vat", "=", "x"]]
    text = await _refusal(bridge, "search_records", model=LEAD, domain=query)
    assert "'owner_vat'" in text
    assert f"'{PARTNER}'" in text


@pytest.mark.asyncio
async def test_a_file_in_a_field_of_a_closed_model_is_closed(odoo: Odoo, bridge: Any) -> None:
    uri = f"odoo://{LEAD}/record/1/partner_image"
    for text in (
        await _refusal(bridge, "read_attachment", uri=uri),
        await _unreadable(bridge, uri),
    ):
        assert "'partner_image'" in text
        assert WHERE in text
    # Nor through the attachment in which Odoo keeps what a stored field holds.
    odoo.tables.rows[ATTACHMENT][OPEN_ROW]["res_field"] = "partner_image"
    await _refusal(bridge, "read_attachment", attachment_id=OPEN_ROW)


@pytest.mark.asyncio
async def test_all_fields_are_those_without_closed_data(bridge: Any) -> None:
    record: dict[str, Any] = {}
    for fields in (None, ["__all__"]):
        found = await _result(bridge, "get_record", model=LEAD, record_id=1, fields=fields)
        rows = await _result(bridge, "search_records", model=LEAD, fields=fields)
        record = found["record"]
        for row in (record, *rows["records"]):
            assert not CLOSED_FIELDS.keys() & row.keys()
    assert {"stage_code", "stage_name", "partner_label", "partner_called"} <= record.keys()
    await _text(bridge, f"odoo://{LEAD}/record/1")

    listed = await _result(bridge, "get_fields", model=LEAD)
    assert {row["name"] for row in listed["fields"]} == FIELDS[LEAD].keys() - CLOSED_FIELDS.keys()
    assert "partner_vat" in listed["note"]
    assert WHERE in listed["note"]
    named = await _result(bridge, "get_fields", model=LEAD, field_names=["name", "partner_vat"])
    assert [row["name"] for row in named["fields"]] == ["name"]
    assert "partner_vat" in named["note"]
    assert "has no field" not in named["note"]
    text = await _text(bridge, f"odoo://{LEAD}/fields")
    assert "\npartner_label:" in text
    assert "\npartner_vat:" not in text


@pytest.mark.asyncio
async def test_the_same_fields_open_with_their_model(odoo: Odoo) -> None:
    async with _bridge(odoo, area_contacts="read") as bridge:
        listed = await _result(bridge, "get_fields", model=LEAD)
        # Still not: what cannot be followed, and a file, which can be anyone's.
        closed = {"lost_link", "lost_field", "file_text", "log_text"}
        closed |= {"order_called", "order_labels"}
        assert {row["name"] for row in listed["fields"]} == FIELDS[LEAD].keys() - closed
        query = [["partner_vat", "=", "x"], ["partner_id.vat", "=", "x"]]
        await _result(bridge, "search_records", model=LEAD, domain=query)


@pytest.mark.asyncio
async def test_fields_that_lead_in_a_circle_are_closed(odoo: Odoo, bridge: Any) -> None:
    circle = {"round": taken("char", "about"), "about": taken("char", "round")}
    odoo.tables.fields[LEAD] |= circle
    text = await _refusal(bridge, "search_records", model=LEAD, fields=["round"])
    assert "'round'" in text


@pytest.mark.asyncio
async def test_a_row_may_show_the_row_it_is_checked_through(odoo: Odoo) -> None:
    """A mail is the message behind it, and its owner is looked at there."""
    odoo.tables.fields["mail.mail"] = {
        **COMMON,
        "mail_message_id": f("many2one", MESSAGE),
        "model": taken("char", "mail_message_id.model"),
        "res_id": taken("many2one_reference", "mail_message_id.res_id"),
        "body": taken("html", "mail_message_id.body"),
        "author_vat": taken("char", "mail_message_id.author_vat"),
    }
    async with _bridge(odoo, **{"mail.mail": "read"}) as bridge:
        listed = await _result(bridge, "get_fields", model="mail.mail")
        names = {row["name"] for row in listed["fields"]}
        assert {"model", "body"} <= names
        assert "author_vat" not in names


@pytest.mark.asyncio
async def test_names_of_users_and_products_stay_readable(bridge: Any) -> None:
    """They are taken from a record that may be closed, but Odoo shows them
    for a link to it anyway. Other fields from there are not shown."""
    query = {"model": "res.users", "domain": [["name", "=", "Me"]]}
    found = await _result(bridge, "search_records", **query, fields=["name", "login"])
    assert found["records"][0]["name"] == "Me"
    await _refusal(bridge, "search_records", **query, fields=["email"])
    desk = {"model": VARIANT, "record_id": 8}
    assert (await _result(bridge, "get_record", **desk))["record"]["name"] == "Desk"
    text = await _refusal(bridge, "get_record", **desk, fields=["list_price"])
    assert f"'{TEMPLATE}'" in text
    context = await _result(bridge, "get_current_context")
    assert (context["user_name"], context["company_name"]) == ("Me", "Mine")


@pytest.mark.asyncio
async def test_linked_records_of_a_closed_model_have_no_names(bridge: Any) -> None:
    names = ["order_ids", "message_ids"]
    found = await _result(bridge, "get_record", model=LEAD, record_id=1, fields=names)
    assert found["record"]["order_ids"] == [6]
    assert found["related_summaries"].keys() == {"message_ids"}


# ---- rows that belong to others ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [ATTACHMENT, MESSAGE, ACTIVITY])
async def test_rows_of_a_closed_owner_stay_closed(bridge: Any, model: str) -> None:
    found = await _result(bridge, "search_records", model=model, fields=["name"])
    assert [row["id"] for row in found["records"]] == [OPEN_ROW, FREE_ROW]
    assert found["total"] == 2
    groups = await _result(bridge, "aggregate_records", model=model, groupby=["name"])
    assert len(groups["groups"]) == 2
    text = await _refusal(bridge, "get_record", model=model, record_id=CLOSED_ROW)
    assert f"'{PARTNER}'" in text
    await _text(bridge, f"odoo://{model}/search")
    assert "2 record(s)" in await _text(bridge, f"odoo://{model}/count")
    await _unreadable(bridge, f"odoo://{model}/record/{CLOSED_ROW}")


@pytest.mark.asyncio
async def test_nothing_is_given_to_or_taken_from_a_closed_owner(odoo: Odoo, bridge: Any) -> None:
    partner = {"res_model": PARTNER, "res_id": 4}
    by_id = {"summary": "x", "res_model_id": MODEL_IDS[PARTNER]}
    lead = {"model": LEAD, "record_id": 1}
    for tool, given in (
        ("read_attachment", {"attachment_id": CLOSED_ROW}),
        ("create_record", {"model": ATTACHMENT, "values": {"name": "x", **partner}}),
        ("create_record", {"model": ACTIVITY, "values": by_id}),
        ("update_record", {"model": ATTACHMENT, "record_id": 1, "values": partner}),
        ("update_record", {"model": ATTACHMENT, "record_id": 2, "values": {"name": "x"}}),
        ("delete_record", {"model": ACTIVITY, "record_id": CLOSED_ROW}),
        ("post_message", {**lead, "body": "x", "attachment_ids": [CLOSED_ROW]}),
        ("post_message", {**lead, "body": "x", "partner_ids": [4]}),
        ("update_record", {**lead, "values": {"file_id": CLOSED_ROW}}),
    ):
        text = await _refusal(bridge, tool, **given)
        assert f"'{PARTNER}'" in text, (tool, given)
    await _unreadable(bridge, f"odoo://attachment/{CLOSED_ROW}")
    assert odoo.changes == []


@pytest.mark.asyncio
async def test_messages_can_only_be_read(odoo: Odoo, bridge: Any) -> None:
    values = {"body": "x", "model": LEAD, "res_id": 1}
    assert WHERE in await _refusal(bridge, "create_record", model=MESSAGE, values=values)
    await _refusal(bridge, "update_record", model=MESSAGE, record_id=1, values={"body": "x"})
    assert odoo.changes == []


# ---- nested commands ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [[0, 0, {"name": "x"}], [1, 6, {"name": "x"}], [2, 6], [3, 6], [4, 6], [5], [6, 0, [6]]],
)
async def test_no_command_changes_a_closed_model(
    odoo: Odoo, bridge: Any, command: list[Any]
) -> None:
    values = {"order_ids": [command]}
    for tool, given in (
        ("update_record", {"record_id": 1, "values": values}),
        ("update_records", {"updates": [{"id": 1, "values": values}]}),
        ("create_record", {"values": values}),
        ("create_records", {"records": [values]}),
    ):
        text = await _refusal(bridge, tool, model=LEAD, **given)
        assert f"'{ORDER}'" in text
        assert WHERE in text
    assert odoo.changes == []


# ---- list_models -------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_models_shows_what_is_open_and_installed(bridge: Any) -> None:
    found = await _result(bridge, "list_models")
    listed = {row["model"]: row for row in found["models"]}
    # crm.tag, for one, is open but not installed here.
    opened = {LEAD, STAGE, ATTACHMENT, MESSAGE, ACTIVITY, VARIANT, LOG}
    assert listed.keys() == opened | {"res.users", "res.company", MODELS}
    assert listed[LEAD]["name"] == f"Name of {LEAD}"
    assert all(listed[LEAD]["operations"].values())
    assert listed["res.users"]["operations"]["write"] is False
    assert found["note"] is None
    templates = await _result(bridge, "list_resource_templates")
    assert set(templates["enabled_models"]) == listed.keys()


@pytest.mark.asyncio
async def test_list_models_says_when_names_could_not_be_read(odoo: Odoo, bridge: Any) -> None:
    def closed(call: Call) -> Any:
        raise Raised("odoo.exceptions.AccessError", "Not for you")

    odoo.run = closed
    found = await _result(bridge, "list_models")
    names = {row["model"]: row["name"] for row in found["models"]}
    assert names["crm.lost.reason"] == "crm.lost.reason"
    assert PARTNER not in names
    assert "names" in found["note"]
    assert "not be installed" in found["note"]
    odoo.run = lambda call: Reply(502, b"")
    assert "installed" not in await _refusal(bridge, "list_models")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["", "{", '{"area_crm":"full"}'])
async def test_list_models_says_where_models_are_opened(odoo: Odoo, raw: str) -> None:
    bridge = server.Bridge(_env(odoo.url, raw))
    found = await _result(bridge, "list_models")
    assert found["models"] == []
    assert WHERE in found["note"]
    assert not (await bridge.call_tool("get_current_context", {})).is_error
    assert odoo.calls == []
    await bridge.aclose()
